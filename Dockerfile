# Views in the team conversation (OpenUI on React): built here, served from static/genui/.
FROM node:22-bookworm-slim AS genui
WORKDIR /b/genui
COPY genui/package.json genui/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY genui/ ./
RUN npm run build

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/data
WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Optional: a headless browser for the browse_page research tool (BROWSER_ENABLED=true). Adds about 400 MB.
ARG WITH_BROWSER=false
RUN if [ "$WITH_BROWSER" = "true" ]; then pip install --no-cache-dir playwright && playwright install --with-deps chromium; fi

COPY app ./app
COPY static ./static
COPY tool_packs ./tool_packs
COPY tests ./tests
COPY --from=genui /b/genui/dist/ ./static/genui/

RUN useradd --create-home --uid 10001 teams && mkdir -p /data && chown teams /data
USER teams
EXPOSE 8080
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers"]
