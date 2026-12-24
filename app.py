import os
import json
import logging
import re
from datetime import datetime
from flask import Flask, Response, jsonify, render_template, request, stream_with_context
from flask_restx import Api, Resource, fields
from prometheus_flask_exporter import PrometheusMetrics
from werkzeug.exceptions import BadRequest, NotFound
from werkzeug.utils import secure_filename
from minio import Minio
from minio.error import S3Error

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Initialize Flask app
app = Flask(__name__)
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY', 'dev-secret-key-change-in-production')
app.config['FLASK_ENV'] = os.getenv('FLASK_ENV', 'development')
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16MB max upload

# Prometheus metrics
metrics = PrometheusMetrics(app)

# Flask-RESTX API documentation
api = Api(
    app,
    version='1.0',
    title='AWS S3 Simulator API',
    description='MinIO-powered S3-compatible local storage API',
    doc='/docs/',
    prefix='/api/v1'
)

# Namespaces
ns_buckets = api.namespace('buckets', description='Bucket operations')
ns_health = api.namespace('health', description='Health checks')
ns_upload = api.namespace('upload', description='File upload operations')
ns_stats = api.namespace('stats', description='Usage statistics')

# API Models
bucket_model = api.model('Bucket', {
    'bucket_name': fields.String(required=True, description='Bucket name', example='my-test-bucket')
})

bucket_response = api.model('BucketResponse', {
    'buckets': fields.List(fields.String, description='List of bucket names')
})

# MinIO Configuration
MINIO_ENDPOINT = os.getenv('MINIO_ENDPOINT', 'localhost:9000')
MINIO_ACCESS_KEY = os.getenv('MINIO_ROOT_USER', 'minioadmin')
MINIO_SECRET_KEY = os.getenv('MINIO_ROOT_PASSWORD', 'minioadmin')
SECURE = os.getenv('MINIO_SECURE', 'false').lower() == 'true'

# S3 errors that are the caller's to fix, with the answer they get
S3_ERRORS = {
    'BucketNotEmpty': (409, 'The bucket is not empty. Delete its files first.'),
    'BucketAlreadyOwnedByYou': (409, 'Bucket already exists'),
    'NoSuchBucket': (404, 'Bucket not found'),
    'NoSuchKey': (404, 'File not found'),
    'InvalidBucketName': (400, 'Invalid bucket name'),
}

def error_response(error):
    """Turn a storage error into a JSON body and a matching HTTP status"""
    if isinstance(error, S3Error) and error.code in S3_ERRORS:
        status, message = S3_ERRORS[error.code]
        return {'success': False, 'error': message}, status
    logger.error(f"Storage error: {error}")
    return {'success': False, 'error': 'Storage is not available right now'}, 503

# S3 Client wrapper using MinIO SDK
class S3Client:
    def __init__(self):
        self.client = None
        self.connected = False
        self.connect()

    def connect(self):
        try:
            # Clean up endpoint for MinIO client (remove http:// or https://)
            endpoint = MINIO_ENDPOINT.replace('http://', '').replace('https://', '')
            
            self.client = Minio(
                endpoint,
                access_key=MINIO_ACCESS_KEY,
                secret_key=MINIO_SECRET_KEY,
                secure=SECURE
            )
            # Test connection
            self.client.list_buckets()
            self.connected = True
            logger.info(f"Successfully connected to MinIO at {endpoint}")
        except Exception as e:
            logger.error(f"Failed to connect to MinIO: {e}")
            self.connected = False

    def list_buckets(self):
        if not self.connected: self.connect()
        if not self.connected: return {'error': 'Not connected to MinIO', 'buckets': []}
        
        try:
            buckets = self.client.list_buckets()
            return {'buckets': [b.name for b in buckets], 'mode': 'live'}
        except Exception as e:
            logger.error(f"Error listing buckets: {e}")
            return {'error': str(e), 'buckets': []}

    def create_bucket(self, bucket_name):
        if not self.connected: self.connect()
        if not self.connected: return {'success': False, 'error': 'Storage is not available right now'}, 503

        try:
            if not self.client.bucket_exists(bucket_name):
                self.client.make_bucket(bucket_name)
                return {'success': True, 'bucket': bucket_name}
            return {'success': False, 'error': 'Bucket already exists'}, 409
        except Exception as e:
            return error_response(e)

    def delete_bucket(self, bucket_name):
        if not self.connected: self.connect()
        
        try:
            self.client.remove_bucket(bucket_name)
            return {'success': True, 'bucket': bucket_name}
        except Exception as e:
            return error_response(e)

    def list_objects(self, bucket_name):
        if not self.connected: self.connect()
        
        try:
            objects = self.client.list_objects(bucket_name, recursive=True)
            obj_list = []
            for obj in objects:
                obj_list.append({
                    'name': obj.object_name,
                    'size': obj.size,
                    'last_modified': obj.last_modified.isoformat() if obj.last_modified else None
                })
            return {'objects': obj_list, 'bucket': bucket_name}
        except Exception as e:
            return error_response(e)

    def open_object(self, bucket_name, object_name):
        """Return the open object. The caller must close it."""
        if not self.connected: self.connect()
        return self.client.get_object(bucket_name, object_name)

    def delete_object(self, bucket_name, object_name):
        if not self.connected: self.connect()

        try:
            # remove_object also succeeds for a missing file, so look first
            self.client.stat_object(bucket_name, object_name)
            self.client.remove_object(bucket_name, object_name)
            return {'success': True, 'bucket': bucket_name, 'object': object_name}
        except Exception as e:
            return error_response(e)

    def upload_file(self, bucket_name, file_obj, object_name, length):
        if not self.connected: self.connect()
        
        try:
            # Ensure bucket exists
            if not self.client.bucket_exists(bucket_name):
                self.client.make_bucket(bucket_name)
            
            self.client.put_object(
                bucket_name,
                object_name,
                file_obj,
                length
            )
            return {'success': True, 'bucket': bucket_name, 'object': object_name}
        except Exception as e:
            return error_response(e)

    def get_stats(self):
        if not self.connected: self.connect()
        
        try:
            buckets = self.client.list_buckets()
            total_buckets = len(buckets)
            total_objects = 0
            total_size = 0
            
            for b in buckets:
                objects = self.client.list_objects(b.name, recursive=True)
                for obj in objects:
                    total_objects += 1
                    total_size += obj.size
            
            return {
                'buckets': total_buckets,
                'objects': total_objects,
                'storage_used_bytes': total_size,
                'status': 'healthy' if self.connected else 'unhealthy'
            }
        except Exception as e:
            logger.error(f"Error getting stats: {e}")
            return {'error': str(e)}

s3_client = S3Client()

# Routes
@app.route('/')
def index():
    return render_template('index.html')

@app.route('/about')
def about():
    return render_template('about.html')

@app.route('/health')
def health():
    """Basic health check for Render"""
    # Check if MinIO is reachable
    s3_client.list_buckets()
    status = 'healthy' if s3_client.connected else 'degraded'
    return jsonify({
        'status': status,
        'service': 'aws-s3-simulator',
        'minio_connected': s3_client.connected
    }), 200 if status == 'healthy' else 503

# API Endpoints
@ns_buckets.route('/')
class BucketList(Resource):
    @ns_buckets.doc('list_buckets')
    def get(self):
        return s3_client.list_buckets()
    
    @ns_buckets.doc('create_bucket')
    @ns_buckets.expect(bucket_model)
    def post(self):
        data = request.get_json()
        bucket_name = data.get('bucket_name')
        if not bucket_name:
            return {'error': 'bucket_name is required'}, 400
            
        # Validation: 3-63 chars, lowercase, numbers, dots, hyphens
        if not re.match(r'^[a-z0-9.-]{3,63}$', bucket_name):
            return {
                'error': 'Invalid bucket name. Rules: 3-63 characters, lowercase letters, numbers, dots (.), and hyphens (-) only.'
            }, 400
            
        return s3_client.create_bucket(bucket_name)

@ns_buckets.route('/<string:bucket_name>')
class Bucket(Resource):
    @ns_buckets.doc('delete_bucket')
    def delete(self, bucket_name):
        return s3_client.delete_bucket(bucket_name)

@ns_buckets.route('/<string:bucket_name>/objects')
class ObjectList(Resource):
    @ns_buckets.doc('list_objects')
    def get(self, bucket_name):
        return s3_client.list_objects(bucket_name)

@ns_buckets.route('/<string:bucket_name>/objects/<path:object_name>')
class Object(Resource):
    @ns_buckets.doc('download_object')
    @ns_buckets.produces(['application/octet-stream'])
    def get(self, bucket_name, object_name):
        try:
            stored = s3_client.open_object(bucket_name, object_name)
        except Exception as e:
            return error_response(e)

        def chunks():
            try:
                yield from stored.stream(64 * 1024)
            finally:
                stored.close()
                stored.release_conn()

        # Always a download: a file from a visitor must never open as a page here
        response = Response(stream_with_context(chunks()), mimetype='application/octet-stream')
        response.headers.set('Content-Disposition', 'attachment', filename=object_name.rsplit('/', 1)[-1])
        response.headers['X-Content-Type-Options'] = 'nosniff'
        if stored.headers.get('Content-Length'):
            response.headers['Content-Length'] = stored.headers['Content-Length']
        return response

    @ns_buckets.doc('delete_object')
    def delete(self, bucket_name, object_name):
        return s3_client.delete_object(bucket_name, object_name)

@ns_upload.route('/')
class Upload(Resource):
    @ns_upload.doc('upload_file')
    def post(self):
        if 'file' not in request.files:
            return {'error': 'No file part'}, 400
        file = request.files['file']
        if file.filename == '':
            return {'error': 'No selected file'}, 400
        
        bucket_name = request.form.get('bucket', 'default')
        object_name = secure_filename(file.filename)
        if not object_name:
            return {'error': 'The file name needs at least one Latin letter or digit'}, 400
        
        # Get file size
        file.seek(0, os.SEEK_END)
        size = file.tell()
        file.seek(0)
        
        return s3_client.upload_file(bucket_name, file, object_name, size)

@ns_stats.route('/')
class Stats(Resource):
    @ns_stats.doc('get_stats')
    def get(self):
        return s3_client.get_stats()

if __name__ == '__main__':
    port = int(os.getenv('PORT', 5000))
    app.run(host='0.0.0.0', port=port)