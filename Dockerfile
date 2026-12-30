FROM python:3.11-slim

WORKDIR /app

# Install required Linux system libraries
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    libatomic1 \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements
COPY requirements.txt .

# Install Python dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Install Playwright Chromium and dependencies
RUN python -m playwright install --with-deps chromium

# Copy project files
COPY . .

# Expose Streamlit port
EXPOSE 8501

# Start Streamlit
CMD ["sh", "-c", "streamlit run ui/app.py --server.address=0.0.0.0 --server.port=${PORT:-8501}"]