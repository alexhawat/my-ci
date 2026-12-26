"""Worker-side review transport. Only the worker can reach provider hosts."""

import asyncio
import base64
import json
import re
import tarfile
from pathlib import Path

from localci.agent_sandbox import BASES, DEFAULT_MODELS, ProviderRelay, provider
from localci.review_pipeline import BUILTIN_KEYS

INSPECT = (
    "{{.HostConfig.NetworkMode}} {{.HostConfig.Privileged}} {{len .Mounts}} "
    "{{.Config.User}} {{json .HostConfig.CapDrop}} {{json .HostConfig.SecurityOpt}}"
)
ISOLATED = 'none false 0 mergecraft ["ALL"] ["no-new-privileges"]'


def pack_review(source: Path, destination: Path):
    # docker cp defaults to root ownership. Preserve executable bits and links,
    # but never follow links, import special bits or depend on the worker's UID.
    def owner(entry: tarfile.TarInfo):
        entry.uid = entry.gid = 10001
        entry.uname = entry.gname = ""
        entry.mode = 0o700 if entry.isdir() or entry.mode & 0o111 else 0o600
        return entry

    with tarfile.open(destination, "w") as archive:
        archive.add(source, arcname="review", filter=owner)


class ReviewRelay:
    def __init__(self, config: dict, credentials: dict[str, str], *, pipeline: bool):
        self.routes: dict[str, ProviderRelay] = {}
        self.names: dict[str, str] = {}
        self.environment: dict[str, str] = {}
        if pipeline:
            for agent in config["agents"].values():
                for model, name in zip(
                    agent.get("modelChain", []), agent.get("credentialEnv", []), strict=True
                ):
                    if name.startswith("LOCALCI_REVIEW_KEY_"):
                        self.add(model, name, credentials)
        else:
            models = config.get("models") or DEFAULT_MODELS.split(",")
            for model in models:
                label = model.split("/", 1)[0]
                key = BUILTIN_KEYS.get(label)
                if key not in credentials:
                    key = next(
                        (
                            name + "_API_KEY"
                            for name, value in credentials.items()
                            if re.fullmatch(r"LLM_PROVIDER_[0-9]+", name) and value == label
                        ),
                        None,
                    )
                if key and key in credentials:
                    self.add(model, key, credentials)
            # Pin the implicit roster to the models the worker can actually serve.
            if self.routes and not config.get("models"):
                config["models"] = list(self.routes)
        if not self.routes:
            raise ValueError(
                "Configure an isolated review model and credential for OpenAI, Anthropic or Google"
            )

    def add(self, model: str, name: str, credentials: dict[str, str]):
        try:
            key = BUILTIN_KEYS[provider(model)]
        except ValueError:
            raise ValueError(
                "Unsupported isolated review provider or model. Choose OpenAI, Anthropic or Google."
            ) from None
        if model in self.routes and credentials[self.names[model]] != credentials[name]:
            raise ValueError("Use one credential per isolated review model")
        self.names[model] = name
        self.routes[model] = ProviderRelay(model, {key: credentials[name]})
        self.environment[name] = self.environment[key] = "worker-relay"

    def endpoints(self):
        return {
            r.provider: "http://127.0.0.1:18765/" + r.provider + BASES[r.provider][1]
            for r in self.routes.values()
        }

    async def post(self, path: str, body: bytes):
        label, separator, suffix = path.removeprefix("/").partition("/")
        for relay in self.routes.values():
            if relay.provider == label and separator:
                result = await relay.post("/" + suffix, body)
                if result[0] != 403 or result[2] != b"Denied":
                    return result
        return 403, "text/plain", b"Denied"

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            while frame := await reader.readline():
                packet = json.loads(frame)
                if (
                    not isinstance(packet, list)
                    or len(packet) != 2
                    or not all(isinstance(v, str) for v in packet)
                ):
                    raise ValueError
                path, encoded = packet
                payload = base64.b64decode(encoded, validate=True)
                code, mime, body = await self.post(path, payload)
                writer.write(json.dumps([code, mime, base64.b64encode(body).decode()]).encode() + b"\n")
                await writer.drain()
        except (ValueError, RecursionError):
            # Neither the frame nor the exception text belongs in the run log.
            raise RuntimeError("Invalid isolated review relay frame") from None
        finally:
            # Release the bridge even when the frame is malformed or too large.
            writer.close()
