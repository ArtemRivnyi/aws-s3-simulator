# Contributing to AWS S3 Simulator

Thank you for contributing to the S3 Simulator!

## 🚀 Development Setup

1. Clone repository and set up virtual environment:
   ```bash
   git clone https://github.com/ArtemRivnyi/aws-s3-simulator.git
   cd aws-s3-simulator
   python -m venv venv
   source venv/bin/activate  # or venv\Scripts\activate on Windows
   pip install -r requirements.txt
   ```
2. Start MinIO backend container:
   ```bash
   docker compose up -d
   ```
3. Run the Flask application:
   ```bash
   python app.py
   ```
4. Run tests:
   ```bash
   pytest tests/ -v
   ```
