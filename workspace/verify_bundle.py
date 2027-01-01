#!/usr/bin/env python3
"""Offline YAML + key structural checks, not Docker schema/runtime validation.

Uses PyYAML only as a validation tool; workspace.py remains standard-library-only.
Never load .env or print expanded credential values.
"""
from pathlib import Path
import sys


def main():
    try:
        import yaml
    except ImportError:
        print("Validation needs PyYAML, or use docker compose config --quiet.", file=sys.stderr)
        return 1

    class UniqueLoader(yaml.SafeLoader):
        pass

    def mapping(loader, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if key in result:
                raise ValueError("duplicate YAML mapping key")
            result[key] = loader.construct_object(value_node, deep=deep)
        return result

    UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    here = Path(__file__).resolve().parent
    root = here.parent
    portable = yaml.load((here / "docker-compose.portable.yml").read_text(), Loader=UniqueLoader)
    nas = yaml.load((root / "luxury/docker-compose.nas.yml").read_text(), Loader=UniqueLoader)
    services = portable["services"]
    assert set(services) == {"bridge", "workspace", "codex-daemon", "gemini-daemon"}
    assert services["bridge"]["build"]["context"] == "../"
    assert services["bridge"]["build"]["dockerfile"] == "workspace/bridge.Dockerfile"
    assert services["workspace"]["build"] == "."
    assert services["bridge"]["ports"] == ["127.0.0.1:8000:8000"]
    assert services["workspace"]["ports"] == ["127.0.0.1:8010:8010"]
    for name, service in services.items():
        assert service["mem_limit"] == "256m"
        assert service["memswap_limit"] == "256m"
        assert float(service["cpus"]) == 0.5
        assert "network_mode" not in service and not service.get("privileged", False)
        assert service["logging"] == {"driver": "json-file", "options": {"max-size": "10m", "max-file": "3"}}
        if name.endswith("-daemon"):
            assert service["profiles"] == ["agents"]
            assert service["init"] is True
            assert "env_file" not in service
            assert service["environment"]["BRIDGE_KEY_FILE"].startswith("/run/secrets/")
            assert service["environment"]["BRIDGE_ALLOW_PRIVATE_HTTP"] == "1"
            assert service["environment"]["AGENT_STATE_DIR"] != service["environment"]["AGENT_WORK_DIR"]
            assert not any(key.startswith("KEY_") for key in service["environment"])
            assert service["tmpfs"] and all(item.startswith("/tmp:") for item in service["tmpfs"])
            assert "ports" not in service
            assert service["read_only"] is True and service["cap_drop"] == ["ALL"]
            assert service["security_opt"] == ["no-new-privileges:true"]
        else:
            assert "profiles" not in service
            assert service["env_file"] == ".env"
    assert sum(float(service["cpus"]) for service in services.values()) <= 2
    assert sum(int(service["mem_limit"][:-1]) for service in services.values()) == 1024
    assert set(nas["services"]) == {"workspace"}
    service = nas["services"]["workspace"]
    assert service["build"]["context"] == "../workspace"
    assert service["env_file"] == "./.env"
    assert service["mem_limit"] == "256m"
    assert service["memswap_limit"] == "256m" and float(service["cpus"]) == 0.5
    assert service["ports"] == ["127.0.0.1:8010:8010"]
    assert service["volumes"] == ["/share/CACHEDEV1_DATA/docker/bridge-workspace/data:/data"]
    for folder in (here, root / "luxury"):
        example = dict(line.split("=", 1) for line in (folder / ".env.example").read_text().splitlines()
                       if line and not line.startswith("#"))
        assert example["BRIDGE_MEMBERS"] == "alice,bob,codex,gemini"
        assert all(example["KEY_" + member.upper()].startswith("CHANGE_ME")
                   for member in example["BRIDGE_MEMBERS"].split(","))
    assert "--no-access-log" in (here / "bridge.Dockerfile").read_text()
    assert (root / "luxury/deploy-hoody.md").is_file()
    print("PASS: both Compose YAML files parsed; paths, profiles, RAM/swap/CPU budgets, loopback ports and placeholders checked.")
    print("Not checked: Docker Compose schema, image build, container runtime or external services.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
