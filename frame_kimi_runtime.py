"""Run the official Kimi Code agent over its JSON-RPC Agent Client Protocol."""
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def prepare_launch(node, cli, python, directory, context_file, provider, binding, images, persona, mcp, env):
    home = directory / "kimi-frame"
    profiles = home / "agents"
    profiles.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(
        f'default_model = "{provider.model}"\n'
        f'[providers.frame]\ntype = "kimi"\nbase_url = "{provider.base_url}"\n'
        'api_key_env = "MOONSHOT_API_KEY"\n'
        f'[models."{provider.model}"]\nprovider = "frame"\nmodel = "{provider.model}"\n'
        'max_context_size = 1048576\ncapabilities = ["image_in", "thinking", "tool_use"]\n'
        '[mcp]\ndefault_deferred = false\nstartup_wait_ms = 25000\ntool_timeout_ms = 600000\n'
        '[[permission.rules]]\ndecision = "allow"\npattern = "mcp__frame__*"\n', encoding="utf-8")
    (profiles / "agent.md").write_text(
        "---\nname: agent\ndescription: 车架图纸项目助手\noverride: true\n"
        "tools: [mcp__frame__*]\nsubagents: []\n---\n" + persona, encoding="utf-8")
    server = {"name": "frame", "command": mcp["command"], "args": mcp["args"],
              "env": [{"name": k, "value": v} for k, v in mcp["env"].items()]}
    server["env"].append({"name": "FRAME_MCP_SCHEMA", "value": "kimi"})
    options = context_file.with_name("acp.json")
    options.write_text(json.dumps({"node": str(node), "cli": str(cli), "binding": binding,
                                   "server": server, "images": list(images),
                                   "model": provider.model}, ensure_ascii=False), encoding="utf-8")
    env.update(KIMI_CODE_HOME=str(home), MOONSHOT_API_KEY=provider.api_key, PYTHONUTF8="1")
    return [str(python), "-X", "utf8", str(Path(__file__).resolve()), str(options)], env


def emit(tag, **fields):
    print(json.dumps({"type": tag, **fields}, ensure_ascii=True), flush=True)


class AgentClient:
    def __init__(self, process):
        self.process = process
        self.counter = 0
        self.answer = []
        self.live = False
        self.last_pulse = 0.0

    def write(self, message):
        self.process.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
        self.process.stdin.flush()

    def request(self, method, **params):
        self.counter += 1
        self.write({"id": self.counter, "method": method, "params": params})
        for line in self.process.stdout:
            message = json.loads(line)
            if "method" in message:
                if "id" in message:
                    if message["method"] == "session/request_permission":
                        self.write({"id": message["id"], "result": {"outcome": {"outcome": "cancelled"}}})
                    else:
                        self.write({"id": message["id"], "error": {"code": -32601, "message": "Unsupported"}})
                elif self.live and message["method"] == "session/update":
                    self.update(message["params"]["update"])
            elif message.get("id") == self.counter:
                if "error" in message:
                    raise RuntimeError(json.dumps(message["error"], ensure_ascii=False))
                return message["result"]
        raise RuntimeError("助手进程提前退出。")

    def update(self, update):
        kind = update["sessionUpdate"]
        if kind in ("agent_message_chunk", "agent_thought_chunk"):
            if kind == "agent_message_chunk" and update["content"]["type"] == "text":
                self.answer.append(update["content"]["text"])
            now = time.monotonic()
            if now - self.last_pulse >= 4:
                emit("frame_progress", phase="provider_chunk")
                self.last_pulse = now
        elif kind == "tool_call":
            emit("tool_call", tool=update.get("title", ""), callId=update["toolCallId"])
        elif kind == "tool_call_update" and update.get("status") in ("completed", "failed"):
            emit("tool_result", callId=update["toolCallId"], status=update["status"])


def run(options, prompt):
    parts = [{"type": "text", "text": prompt}]
    for image in options["images"]:
        data = base64.b64encode(Path(image["path"]).read_bytes()).decode("ascii")
        parts.append({"type": "image", "mimeType": image["mime"], "data": data})
    with subprocess.Popen([options["node"], options["cli"], "acp"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as child:
        try:
            client = AgentClient(child)
            init = client.request("initialize", protocolVersion=1, clientCapabilities={})
            if len(parts) > 1 and not init["agentCapabilities"]["promptCapabilities"].get("image"):
                raise RuntimeError("所选线路无法接收图片。")
            params = {"cwd": os.getcwd(), "mcpServers": [options["server"]]}
            sid = options["binding"]
            if sid:
                result = client.request("session/load", sessionId=sid, **params)
            else:
                result = client.request("session/new", **params)
                sid = result["sessionId"]
            # Verify the actual selection before sending the user's content.
            client.request("session/set_model", sessionId=sid, modelId=options["model"])
            emit("session", sessionId=sid)
            client.live = True
            emit("frame_progress", phase="provider_start")
            result = client.request("session/prompt", sessionId=sid, prompt=parts)
            if result["stopReason"] != "end_turn":
                raise RuntimeError("请求未完整结束：" + result["stopReason"])
            emit("final", text="".join(client.answer))
        finally:
            child.kill()


if __name__ == "__main__":
    try:
        run(json.loads(Path(sys.argv[1]).read_bytes()), sys.stdin.buffer.read().decode("utf-8"))
    except Exception as exc:
        # The parent maps transport diagnostics to neutral, user-facing errors.
        message=str(exc).replace(os.environ.get("MOONSHOT_API_KEY") or "\0", "[hidden]")
        try:
            diagnostic=Path(sys.argv[1]).resolve().parent.parent/"last_runtime_error.json"
            diagnostic.write_text(json.dumps({'type':type(exc).__name__,'message':message},ensure_ascii=False),encoding='utf-8')
        except OSError:
            pass
        emit("error", message=message)
        sys.exit(1)
