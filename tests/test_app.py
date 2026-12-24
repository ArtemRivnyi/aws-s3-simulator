import pytest
from unittest.mock import MagicMock, patch
import sys
import os

# Add root directory to path so we can import app
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from minio.error import S3Error

from app import app, s3_client

@pytest.fixture
def client():
    app.config['TESTING'] = True
    with app.test_client() as client:
        yield client

@pytest.fixture
def mock_minio():
    with patch('app.Minio') as mock:
        yield mock

def test_health_check(client, mock_minio):
    """Test health check endpoint"""
    # Mock s3_client connection status
    s3_client.connected = True
    
    response = client.get('/health')
    assert response.status_code == 200
    data = response.get_json()
    assert data['status'] == 'healthy'
    assert data['service'] == 'aws-s3-simulator'

def test_list_buckets(client, mock_minio):
    """Test list buckets endpoint"""
    # Mock the s3_client.client.list_buckets method
    mock_bucket = MagicMock()
    mock_bucket.name = 'test-bucket'
    s3_client.client = MagicMock()
    s3_client.client.list_buckets.return_value = [mock_bucket]
    s3_client.connected = True

    response = client.get('/api/v1/buckets/')
    assert response.status_code == 200
    data = response.get_json()
    assert 'buckets' in data
    assert 'test-bucket' in data['buckets']

def test_create_bucket_missing_name(client):
    """Test create bucket with missing name"""
    response = client.post('/api/v1/buckets/', json={})
    assert response.status_code == 400
    data = response.get_json()
    assert 'error' in data


def s3_error(code):
    return S3Error(code, code, 'resource', 'request', 'host', MagicMock())


@pytest.fixture
def storage():
    """A connected storage client whose MinIO SDK is mocked"""
    s3_client.client = MagicMock()
    s3_client.connected = True
    return s3_client.client


def test_download_is_always_an_attachment(client, storage):
    stored = MagicMock(headers={'Content-Length': '9'})
    stored.stream.return_value = iter([b'<b>hi', b'</b>'])
    storage.get_object.return_value = stored

    response = client.get('/api/v1/buckets/demo/objects/docs/page.html')

    assert response.status_code == 200
    assert response.data == b'<b>hi</b>'
    assert response.mimetype == 'application/octet-stream'
    assert response.headers['Content-Disposition'] == 'attachment; filename=page.html'
    storage.get_object.assert_called_once_with('demo', 'docs/page.html')
    stored.release_conn.assert_called_once()


def test_download_missing_file(client, storage):
    storage.get_object.side_effect = s3_error('NoSuchKey')
    response = client.get('/api/v1/buckets/demo/objects/nope.txt')
    assert response.status_code == 404
    assert response.get_json()['error'] == 'File not found'


def test_delete_file(client, storage):
    response = client.delete('/api/v1/buckets/demo/objects/a.txt')
    assert response.status_code == 200
    storage.remove_object.assert_called_once_with('demo', 'a.txt')


def test_delete_missing_file(client, storage):
    storage.stat_object.side_effect = s3_error('NoSuchKey')
    assert client.delete('/api/v1/buckets/demo/objects/a.txt').status_code == 404
    storage.remove_object.assert_not_called()


def test_delete_bucket_with_files_explains_why(client, storage):
    storage.remove_bucket.side_effect = s3_error('BucketNotEmpty')
    response = client.delete('/api/v1/buckets/demo')
    assert response.status_code == 409
    assert 'not empty' in response.get_json()['error']


def test_unexpected_storage_error_is_not_leaked(client, storage):
    storage.remove_bucket.side_effect = RuntimeError('minio:9000 refused')
    response = client.delete('/api/v1/buckets/demo')
    assert response.status_code == 503
    assert 'minio' not in response.get_json()['error']
