#!/usr/bin/env python3
"""Apply syscc's repository-variable-driven changes to an upstream RustDesk checkout."""

import os
import re
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(os.environ.get("SYSCC_SOURCE_ROOT", os.environ.get("GITHUB_WORKSPACE", Path.cwd()))).resolve()
SRC_PATH = ROOT / "src/common.rs"
HBB_CONFIG_PATH = ROOT / "libs/hbb_common/src/config.rs"
PRE_ELEVATE_SERVICE_MARKER = "// syscc pre-elevate-service default"


def get_required_variable(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(
            f"Required repository variable {name} is empty or not configured"
        )
    return value


def get_optional_variable(name: str) -> str:
    return os.environ.get(name, "").strip()


def rust_string(value: str, name: str) -> str:
    if "\r" in value or "\n" in value:
        raise RuntimeError(f"Repository variable {name} must not contain a newline")
    escaped = []
    for character in value:
        codepoint = ord(character)
        if character == "\\":
            escaped.append("\\\\")
        elif character == '"':
            escaped.append('\\"')
        elif character == "\t":
            escaped.append("\\t")
        elif codepoint < 0x20:
            escaped.append(f"\\x{codepoint:02x}")
        else:
            escaped.append(character)
    return '"' + "".join(escaped) + '"'


def replace_regex_once(
    text: str, pattern: str, replacement: str, description: str
) -> str:
    matches = list(re.finditer(pattern, text, re.MULTILINE))
    if len(matches) != 1:
        raise RuntimeError(
            f"Expected exactly one upstream {description} declaration, found {len(matches)}"
        )
    match = matches[0]
    return text[: match.start()] + replacement + text[match.end() :]


def replace_api_server(source: str, api_server: str) -> str:
    if not api_server:
        return source

    if source.count("fn get_api_server_(") != 1:
        raise RuntimeError("Expected exactly one upstream API server function")
    function_start = source.index("fn get_api_server_(")
    function_end = source.find("\n}\n", function_start)
    if function_end < 0:
        raise RuntimeError("Could not find the end of the upstream API server function")

    function = source[function_start:function_end]
    matches = list(
        re.finditer(r'(?m)^(\s*)"https?://[^"\n]+"\.to_owned\(\)$', function)
    )
    if len(matches) != 1:
        raise RuntimeError(
            f"Expected exactly one API server fallback in upstream function, found {len(matches)}"
        )
    match = matches[0]
    replacement = f'{match.group(1)}{rust_string(api_server, "API_SERVER")}.to_owned()'
    function = function[: match.start()] + replacement + function[match.end() :]
    return source[:function_start] + function + source[function_end:]


def apply_source_overrides() -> None:
    if not SRC_PATH.is_file():
        raise RuntimeError(f"Missing source file: {SRC_PATH}")

    api_server = get_optional_variable("API_SERVER")
    if api_server:
        source = SRC_PATH.read_text(encoding="utf-8")
        SRC_PATH.write_text(replace_api_server(source, api_server), encoding="utf-8")


def apply_hbb_config_override() -> None:
    if not HBB_CONFIG_PATH.is_file():
        raise RuntimeError(f"Missing hbb_common config: {HBB_CONFIG_PATH}")

    server_domain = rust_string(
        get_required_variable("SERVER_DOMAIN"), "SERVER_DOMAIN"
    )
    public_key = rust_string(
        get_required_variable("SERVER_PUBLIC_KEY"), "SERVER_PUBLIC_KEY"
    )
    config = HBB_CONFIG_PATH.read_text(encoding="utf-8")
    config = replace_regex_once(
        config,
        r"(?m)^pub const RENDEZVOUS_SERVERS: &\[&str\] = &\[\"[^\"\n]*\"\];$",
        f"pub const RENDEZVOUS_SERVERS: &[&str] = &[{server_domain}];",
        "rendezvous server",
    )
    config = replace_regex_once(
        config,
        r"(?m)^pub const RS_PUB_KEY: &str = \"[^\"\n]*\";$",
        f"pub const RS_PUB_KEY: &str = {public_key};",
        "rendezvous public key",
    )

    required = (
        f"pub const RENDEZVOUS_SERVERS: &[&str] = &[{server_domain}];",
        f"pub const RS_PUB_KEY: &str = {public_key};",
    )
    if any(value not in config for value in required):
        raise RuntimeError("hbb_common config override validation failed")
    HBB_CONFIG_PATH.write_text(config, encoding="utf-8")


def apply_pre_elevate_service() -> None:
    core_main = (ROOT / "src/core_main.rs").read_text(encoding="utf-8")
    if not re.search(
        r'LocalConfig::get_option\("pre-elevate-service"\)\s*==\s*"Y"', core_main
    ):
        raise RuntimeError("Selected source does not support pre-elevate-service")

    source = SRC_PATH.read_text(encoding="utf-8")
    block = "\n".join(
        [
            f"    {PRE_ELEVATE_SERVICE_MARKER}",
            "    #[cfg(windows)]",
            "    {",
            "        config::DEFAULT_LOCAL_SETTINGS.write().unwrap()",
            '            .entry("pre-elevate-service".to_string())',
            '            .or_insert("Y".to_string());',
            "    }",
        ]
    )
    if PRE_ELEVATE_SERVICE_MARKER not in source:
        source = replace_regex_once(
            source,
            r"^pub fn load_custom_client\(\) \{$",
            "pub fn load_custom_client() {\n" + block,
            "custom-client loader",
        )
    if source.count(PRE_ELEVATE_SERVICE_MARKER) != 1 or block not in source:
        raise RuntimeError("pre-elevate-service override validation failed")
    SRC_PATH.write_text(source, encoding="utf-8")


if __name__ == "__main__":
    if get_optional_variable("FIXED_PASSWORD"):
        raise RuntimeError("FIXED_PASSWORD is disabled for distributable clients")
    applied_source = os.environ.get("APPLY_SYSCC_OVERRIDES", "true") == "true"
    applied_hbb = os.environ.get(
        "APPLY_HBB_CONFIG_OVERRIDES",
        os.environ.get("APPLY_SYSCC_OVERRIDES", "true"),
    ) == "true"
    if os.environ.get("SYSCC_DISTRIBUTION") == "true":
        domain = get_required_variable("SERVER_DOMAIN") if applied_hbb else ""
        api = get_optional_variable("API_SERVER") if applied_source else ""
        for endpoint in ("//" + domain if domain else "", api):
            if not endpoint:
                continue
            parsed = urlsplit(endpoint)
            host = (parsed.hostname or "").rstrip(".")
            if (not host or parsed.username is not None or parsed.password is not None
                    or host.endswith((".invalid", ".example", ".test"))
                    or host in {"localhost", "example.org", "example.com", "example.net"}):
                raise RuntimeError("Invalid or test server address in distribution settings")
    if applied_source:
        apply_source_overrides()
    if applied_hbb:
        apply_hbb_config_override()
    if applied_source or applied_hbb:
        print("Applied syscc repository-variable changes to the checked-out source")
    if os.environ.get("PRE_ELEVATE_SERVICE") == "true":
        apply_pre_elevate_service()
        print("Enabled automatic Windows portable-service elevation by default")
