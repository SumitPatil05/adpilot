# AdPilot hosted demo: the mock Amazon Ads API, AdPilot and the dashboard in one image.
FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml README.md ./
COPY adpilot ./adpilot
RUN pip install --no-cache-dir -e ".[ui,mcp]"   # editable: the demo runs from /app, where .streamlit is
COPY .streamlit ./.streamlit
COPY DEMO.md ./
RUN useradd --create-home adpilot
USER adpilot
EXPOSE 8501
CMD ["python", "-m", "adpilot.demo", "--serve"]
