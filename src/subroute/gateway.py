"""Start the native LiteLLM CLI with persisted subscription models registered."""

import argparse
import os
from pathlib import Path
import tempfile

import yaml


def main() -> None:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--config", type=Path, required=True)
    args, cli_args = parser.parse_known_args()
    source = args.config.resolve()
    os.environ["LITELLM_CONFIG_PATH"] = str(source)

    from litellm.proxy.proxy_cli import run_server
    from subroute.plugins.dynamic_router import control_plane

    native_config = yaml.safe_load(source.read_text(encoding="utf-8"))
    native_config["model_list"] = [
        {**entry, "model_info": {**(entry.get("model_info") or {}), "display_name": entry["model_name"]}}
        for entry in [*control_plane.deployments, *control_plane.catalog_deployments()]
    ]
    for entry in native_config["model_list"]:
        params = entry["litellm_params"]
        if (entry["model_info"].get("source_id") == "ollama" and params["model"].startswith("openai/")
                and params.get("api_base") == "os.environ/OLLAMA_API_BASE"):
            base = os.getenv("OLLAMA_API_BASE") or "http://127.0.0.1:11434"
            entry["litellm_params"] = {**params, "api_base": base.rstrip("/").removesuffix("/v1") + "/v1"}
    if "include" in native_config:
        native_config["include"] = [str((source.parent / path).resolve()) for path in native_config["include"]]
    with tempfile.TemporaryDirectory(prefix="subroute-models-") as directory:
        config = Path(directory) / "litellm.yaml"
        config.write_text(yaml.safe_dump(native_config), encoding="utf-8")
        run_server.main(args=["--config", str(config), *cli_args], prog_name="litellm")


if __name__ == "__main__":
    main()
