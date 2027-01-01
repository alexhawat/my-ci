"""Worker-side review transport. Only the worker can reach provider hosts."""

import asyncio
import base64
import json
import re
import tarfile
from pathlib import Path

from localci.agent_sandbox import BASES, DEFAULT_MODELS, RELAY_KEYS, REVIEW_PROVIDERS, ProviderRelay, provider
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


def provider_entries(config: dict) -> list[dict]:
    entries = config.get("providers")
    return [entry for entry in (entries if isinstance(entries, list) else []) if isinstance(entry, dict)]


def registered_keys(config: dict) -> dict[str, str]:
    """The key variable of each API-key provider the trusted base configuration registers."""
    return {
        entry["label"]: f"LLM_PROVIDER_{entry['envIndex']}_API_KEY"
        for entry in provider_entries(config)
        if isinstance(entry.get("label"), str)
        and isinstance(entry.get("envIndex"), int | str)
        and entry.get("authKind", "api_key") == "api_key"
        # The relay calls fixed endpoints, so a key meant for another host is never used.
        and (not entry.get("url") or own_endpoint(entry))
    }


def own_endpoint(entry: dict) -> bool:
    """Whether a registered URL is exactly the endpoint the relay calls for that provider."""
    url, base = entry.get("url"), BASES.get(entry["label"])
    return isinstance(url, str) and base is not None and url.rstrip("/") == "".join(base)


def mistral_registered(config: dict) -> bool:
    """Whether mergeCraft can run Mistral models with this configuration.

    It has no built-in Mistral provider, runs a registered one only through OpenCode and
    with no harness set for the whole configuration, and the review image picks OpenCode's
    Mistral adapter by the registered URL. Otherwise the review would fail instead of using
    its next model. mergeCraft ignores the case of a label, so a second spelling is ambiguous.
    """
    entries = [
        entry for entry in provider_entries(config) if str(entry.get("label")).strip().lower() == "mistral"
    ]
    return (
        len(entries) == 1
        and "mistral" in registered_keys(config)
        and own_endpoint(entries[0])
        and entries[0].get("harness") == "opencode"
        and config.get("harness") is None
    )


def labelled_key(label: str, config: dict, credentials: dict[str, str]) -> str | None:
    """The key of a slot whose stored LLM_PROVIDER_<n> names this provider.

    The base configuration decides first: a provider it registers only for another host or
    login, or a slot it gives to another provider, never supplies a key here.
    """
    entries = provider_entries(config)
    if label not in registered_keys(config) and any(entry.get("label") == label for entry in entries):
        return None
    taken = {f"LLM_PROVIDER_{entry.get('envIndex')}" for entry in entries if entry.get("label") != label}
    for name, value in credentials.items():
        if re.fullmatch(r"LLM_PROVIDER_[0-9]+", name) and value == label and name not in taken:
            return name + "_API_KEY"
    return None


class ReviewRelay:
    def __init__(self, config: dict, credentials: dict[str, str], *, pipeline: bool):
        self.routes: dict[str, ProviderRelay] = {}
        self.names: dict[str, str] = {}
        self.environment: dict[str, str] = {}
        self.skipped: list[str] = []  # Configured models no isolated review can reach.
        if pipeline:
            for agent in config["agents"].values():
                for model, name in zip(
                    agent.get("modelChain", []), agent.get("credentialEnv", []), strict=True
                ):
                    if name.startswith("LOCALCI_REVIEW_KEY_"):
                        if model.startswith("mistral/") and not mistral_registered(config):
                            raise ValueError(
                                "Register mistral in the trusted base mergeCraft configuration with "
                                "harness opencode, authKind api_key and url https://api.mistral.ai/v1"
                            )
                        self.add(model, name, credentials)
        else:
            models = config.get("models") or DEFAULT_MODELS.split(",")
            registered = registered_keys(config)
            for model in models:
                label = model.split("/", 1)[0]
                key = registered.get(label)
                if label not in REVIEW_PROVIDERS or (
                    # mergeCraft reads a Mistral key only from the registered slot.
                    label == "mistral"
                    and not (mistral_registered(config) and key and credentials.get(key, "").strip())
                ):
                    self.skipped.append(model)
                    continue
                if key not in credentials:
                    key = BUILTIN_KEYS.get(label)
                if key not in credentials:
                    key = labelled_key(label, config, credentials)
                if key and key in credentials:
                    self.add(model, key, credentials)
            if self.routes and self.skipped:
                self.drop_skipped(config)
            # Pin the implicit roster to the models the worker can actually serve.
            if self.routes and not config.get("models"):
                config["models"] = list(self.routes)
        if not self.routes:
            raise ValueError(
                "Configure an isolated review model and credential for OpenAI, Anthropic, Google, "
                "OpenCode Go or Mistral"
            )

    def drop_skipped(self, config: dict):
        """Remove unreachable fallbacks, so a run reports its own failure and not theirs."""
        config["models"] = [model for model in config["models"] if model not in self.skipped]
        agents = config.get("agents")
        for agent in agents.values() if isinstance(agents, dict) else []:
            # credentialEnv pairs with modelChain by position, so leave such a chain whole.
            if isinstance(agent, dict) and agent.get("modelChain") and not agent.get("credentialEnv"):
                chain = [model for model in agent["modelChain"] if model not in self.skipped]
                agent["modelChain"] = chain or agent["modelChain"]

    def add(self, model: str, name: str, credentials: dict[str, str]):
        try:
            key = RELAY_KEYS[provider(model, REVIEW_PROVIDERS)]
        except ValueError:
            raise ValueError(
                "Unsupported isolated review provider or model. "
                "Choose OpenAI, Anthropic, Google, OpenCode Go or Mistral."
            ) from None
        if model in self.routes and credentials[self.names[model]] != credentials[name]:
            raise ValueError("Use one credential per isolated review model")
        self.names[model] = name
        self.routes[model] = ProviderRelay(model, {key: credentials[name]}, allowed=REVIEW_PROVIDERS)
        self.environment[name] = self.environment[key] = "worker-relay"

    def endpoints(self):
        return {
            r.provider: "http://127.0.0.1:18765/" + r.provider + BASES[r.provider][1]
            for r in self.routes.values()
        }

    async def post(self, path: str, body: bytes, session: str = ""):
        label, separator, suffix = path.removeprefix("/").partition("/")
        for relay in self.routes.values():
            if relay.provider == label and separator:
                result = await relay.post("/" + suffix, body, session)
                if result[0] != 403 or result[2] != b"Denied":
                    return result
        return 403, "text/plain", b"Denied"

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            while frame := await reader.readline():
                packet = json.loads(frame)
                if (
                    not isinstance(packet, list)
                    or len(packet) not in (2, 3)
                    or not all(isinstance(v, str) for v in packet)
                ):
                    raise ValueError
                path, encoded, *session = packet
                payload = base64.b64decode(encoded, validate=True)
                code, mime, body = await self.post(path, payload, *session)
                writer.write(json.dumps([code, mime, base64.b64encode(body).decode()]).encode() + b"\n")
                await writer.drain()
        except (ValueError, RecursionError):
            # Neither the frame nor the exception text belongs in the run log.
            raise RuntimeError("Invalid isolated review relay frame") from None
        finally:
            # Release the bridge even when the frame is malformed or too large.
            writer.close()
