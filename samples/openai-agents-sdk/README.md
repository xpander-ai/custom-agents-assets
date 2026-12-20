# OpenAI Agents SDK container sample

This is the sample behind **Bring your own container** in xpander. It serves `GET /ping` and `POST /invocations` on port 8080, supports AG-UI and HTTP, and keeps conversation state in `/data`.

From this folder, build with `docker buildx build --platform linux/amd64 --load -t openai-agents-sample .`. For a local health check, run `docker run --rm -p 127.0.0.1:8080:8080 openai-agents-sample` and open `http://127.0.0.1:8080/ping`. On xpander the runtime supplies the model connection and MCP endpoint for each turn.

See the [container guide](https://docs.xpander.ai/use/agents/container-agents) for publishing, runtime setup, attachments and testing.
