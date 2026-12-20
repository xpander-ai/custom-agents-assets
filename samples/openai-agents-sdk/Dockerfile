# OpenAI Agents SDK sample container agent (backend/docs/CONTAINER_AGENTS.md). Build for the fleet:
#   docker buildx build --platform linux/amd64 --provenance=false -t <registry>/openai-agents-sdk:<tag> --push .
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
RUN useradd --create-home --uid 10001 agent && mkdir /data && chown agent /data
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --root-user-action=ignore -r requirements.txt
COPY server.py .
# what this agent serves beyond /ping and /invocations, read by xpander when the agent is saved (CONTAINER_AGENTS.md,
# "Channels and capabilities"): it reads `files`, so channels that bring attachments (email) are offered for it
LABEL ai.xpander.capabilities="files"
# traces would leave for OpenAI's own endpoint, which a turn cannot reach
ENV HOME=/data OPENAI_AGENTS_DISABLE_TRACING=1 PYTHONUNBUFFERED=1
USER agent
EXPOSE 8080
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8080"]
