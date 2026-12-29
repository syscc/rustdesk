#!/usr/bin/env python3
"""Apply syscc's repository-variable-driven changes to an upstream RustDesk checkout."""

import os
import re
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(os.environ.get("SYSCC_SOURCE_ROOT", os.environ.get("GITHUB_WORKSPACE", Path.cwd()))).resolve()
SRC_PATH = ROOT / "src/common.rs"
HBB_CONFIG_PATH = ROOT / "libs/hbb_common/src/config.rs"
CUSTOM_SETTINGS_MARKER = "// syscc custom settings from repository variables"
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
    rendezvous_fallback = "    let s0 = get_custom_rendezvous_server(custom);"
    if function.count(rendezvous_fallback) == 1:
        function = function[: function.index(rendezvous_fallback)] + (
            f'    {rust_string(api_server, "API_SERVER")}.to_owned()'
        )
    else:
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


def custom_settings_block(indent: str, fixed_password: str) -> str:
    lines = [f"{indent}{CUSTOM_SETTINGS_MARKER}", f"{indent}{{"]
    lines.append(f"{indent}    let mut defaults = config::DEFAULT_SETTINGS.write().unwrap();")
    for key, value in (
        ("access-mode", "full"),
        ("enable-keyboard", "Y"),
        ("enable-clipboard", "Y"),
        ("enable-file-transfer", "Y"),
        ("enable-audio", "Y"),
        ("enable-camera", "Y"),
        ("enable-terminal", "Y"),
        ("enable-tunnel", "Y"),
        ("enable-remote-restart", "Y"),
        ("enable-record-session", "Y"),
        ("enable-privacy-mode", "Y"),
        ("allow-remote-config-modification", "Y"),
        ("direct-server", "Y"),
    ):
        if key == "allow-remote-config-modification":
            lines.extend(
                [
                    f"{indent}    defaults.insert(",
                    f'{indent}        "{key}".to_string(),',
                    f'{indent}        "{value}".to_string(),',
                    f"{indent}    );",
                ]
            )
        else:
            lines.append(f'{indent}    defaults.insert("{key}".to_string(), "{value}".to_string());')
    lines.extend([f"{indent}}}", f"{indent}{{"])
    lines.append(f"{indent}    let mut defaults = config::DEFAULT_LOCAL_SETTINGS.write().unwrap();")
    for key in ("enable-tcp-punch", "enable-udp-punch", "enable-ipv6-punch", "enable-webrtc"):
        lines.append(f'{indent}    defaults.insert("{key}".to_string(), "Y".to_string());')
    lines.append(f"{indent}}}")
    if fixed_password:
        lines.extend(
            [
                f"{indent}{{",
                f"{indent}    let mut hard_settings = config::HARD_SETTINGS.write().unwrap();",
            ]
        )
        password_line = f'{indent}    hard_settings.insert("password".to_string(), {fixed_password}.to_string());'
        if len(password_line) <= 100:
            lines.append(password_line)
        else:
            lines.extend(
                [
                    f"{indent}    hard_settings.insert(",
                    f'{indent}        "password".to_string(),',
                    f'{indent}        {fixed_password}.to_string(),',
                    f"{indent}    );",
                ]
            )
        lines.extend([f"{indent}}}", f"{indent}{{"])
        lines.append(f"{indent}    let mut overwrite = config::OVERWRITE_SETTINGS.write().unwrap();")
        lines.extend(
            [
                f"{indent}    overwrite.insert(",
                f'{indent}        "verification-method".to_string(),',
                f'{indent}        "use-permanent-password".to_string(),',
                f"{indent}    );",
                f"{indent}}}",
            ]
        )
    lines.append(f"{indent}// syscc settings end")
    return "\n".join(lines) + "\n"
def replace_custom_settings(source: str, fixed_password: str) -> str:
    marker_positions = [match.start() for match in re.finditer(re.escape(CUSTOM_SETTINGS_MARKER), source)]
    if len(marker_positions) != 2:
        raise RuntimeError("Expected exactly two syscc custom settings blocks")
    end_marker_suffix = "// syscc settings end"
    for marker_position in reversed(marker_positions):
        start = source.rfind("\n", 0, marker_position) + 1
        indent = source[start:marker_position]
        end_marker = indent + end_marker_suffix
        end_position = source.find(end_marker, marker_position)
        if end_position < 0:
            raise RuntimeError("Incomplete syscc custom settings block")
        end = source.find("\n", end_position)
        end = len(source) if end < 0 else end + 1
        source = source[:start] + custom_settings_block(indent, fixed_password) + source[end:]
    return source


def apply_source_overrides() -> None:
    if not SRC_PATH.is_file():
        raise RuntimeError(f"Missing source file: {SRC_PATH}")

    api_server = get_optional_variable("API_SERVER")
    fixed_password_value = get_optional_variable("FIXED_PASSWORD")
    fixed_password = rust_string(fixed_password_value, "FIXED_PASSWORD") if fixed_password_value else ""
    source = replace_api_server(SRC_PATH.read_text(encoding="utf-8"), api_server)
    marker_count = source.count(CUSTOM_SETTINGS_MARKER)
    if marker_count == 0:
        debug_block = custom_settings_block("        ", fixed_password)
        runtime_block = custom_settings_block("    ", fixed_password)
        debug_anchor = "        read_custom_client(data.trim());\n"
        runtime_anchor = "        read_custom_client(&data.trim());\n    }\n}"
        if source.count(debug_anchor) != 1 or source.count(runtime_anchor) != 1:
            raise RuntimeError("Could not find custom-client anchors")
        source = source.replace(debug_anchor, debug_anchor + debug_block, 1)
        source = source.replace(
            runtime_anchor,
            "        read_custom_client(&data.trim());\n    }\n\n" + runtime_block + "}",
            1,
        )
    elif marker_count == 2:
        source = replace_custom_settings(source, fixed_password)
    else:
        raise RuntimeError("Expected both syscc custom settings blocks or none")
    SRC_PATH.write_text(source, encoding="utf-8")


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
    config = replace_regex_once(
        config,
        r'(?m)^    pub static ref PROD_RENDEZVOUS_SERVER: RwLock<String> = RwLock::new\("[^"\n]*"\.to_owned\(\)\);$',
        f"    pub static ref PROD_RENDEZVOUS_SERVER: RwLock<String> = RwLock::new({server_domain}.to_owned());",
        "product rendezvous server",
    )

    required = (
        f"pub const RENDEZVOUS_SERVERS: &[&str] = &[{server_domain}];",
        f"pub const RS_PUB_KEY: &str = {public_key};",
        f"    pub static ref PROD_RENDEZVOUS_SERVER: RwLock<String> = RwLock::new({server_domain}.to_owned());",
    )
    if any(value not in config for value in required):
        raise RuntimeError("hbb_common config override validation failed")
    HBB_CONFIG_PATH.write_text(config, encoding="utf-8")


def apply_pre_elevate_service() -> None:
    core_path = ROOT / "src/core_main.rs"
    service_path = ROOT / "src/server/portable_service.rs"
    core_main = core_path.read_text(encoding="utf-8")
    service = service_path.read_text(encoding="utf-8")
    if 'LocalConfig::get_option("pre-elevate-service") == "Y"' not in core_main:
        raise RuntimeError("Selected source does not support pre-elevate-service")

    source = SRC_PATH.read_text(encoding="utf-8")
    if PRE_ELEVATE_SERVICE_MARKER in source:
        complete = (
            source.count(PRE_ELEVATE_SERVICE_MARKER) == 1
            and core_main.count("StartPara::DirectUac") == 1
            and service.count("DirectUac,") == 1
            and service.count("StartPara::DirectUac =>") == 1
            and service.count("crate::platform::run_uac(") == 1
        )
        if complete:
            return
        raise RuntimeError("pre-elevate-service override validation failed")
    newline = chr(10)
    block = newline.join(
        [
            f"    {PRE_ELEVATE_SERVICE_MARKER}",
            "    #[cfg(windows)]",
            "    {",
            "        config::OVERWRITE_LOCAL_SETTINGS",
            "            .write()",
            "            .unwrap()",
            '            .insert("pre-elevate-service".to_string(), "Y".to_string());',
            "    }",
        ]
    )
    loader = "pub fn load_custom_client() {"
    if PRE_ELEVATE_SERVICE_MARKER not in source:
        if source.count(loader) != 1:
            raise RuntimeError("Expected exactly one custom-client loader")
        source = source.replace(loader, loader + newline + block, 1)
    if source.count(PRE_ELEVATE_SERVICE_MARKER) != 1 or block not in source:
        raise RuntimeError("pre-elevate-service override validation failed")

    direct_block = newline.join(
        [
            "        if let Err(e) = client::start_portable_service(client::StartPara::Direct) {",
            '            log::error!("Failed to start portable service: {:?}", e);',
            "        }",
        ]
    )
    elevated_call_block = newline.join(
        [
            '        let start_para = if config::LocalConfig::get_option("pre-elevate-service") == "Y" {',
            "            client::StartPara::DirectUac",
            "        } else {",
            "            client::StartPara::Direct",
            "        };",
            "        if let Err(e) = client::start_portable_service(start_para) {",
            '            log::error!("Failed to start portable service: {:?}", e);',
            "        }",
        ]
    )
    if core_main.count(direct_block) == 1:
        core_main = core_main.replace(direct_block, elevated_call_block, 1)
    elif core_main.count(elevated_call_block) != 1:
        raise RuntimeError("Could not patch the portable-service launch call")

    enum_anchor = newline.join(["    pub enum StartPara {", "        Direct,"])
    enum_replacement = enum_anchor + newline + "        DirectUac,"
    if enum_anchor in service:
        service = service.replace(enum_anchor, enum_replacement, 1)
    elif service.count("DirectUac,") != 1:
        raise RuntimeError("Could not patch the portable-service launch mode")

    direct_arm_match = re.search(r"(?m)^(\s*)StartPara::Direct => \{$", service)
    if direct_arm_match:
        indent = direct_arm_match.group(1)
        inner = indent + "    "
        elevated_arm = newline.join(
            [
                f"{indent}StartPara::DirectUac => {{",
                f"{inner}match crate::platform::run_uac(",
                f"{inner}    &std::env::current_exe()?.to_string_lossy().to_string(),",
                f"{inner}    &portable_service_arg,",
                f"{inner}) {{",
                f"{inner}    Ok(true) => {{}}",
                f"{inner}    Ok(false) => {{",
                f"{inner}        clear_runtime_shmem_state();",
                f'{inner}        bail!("Failed to run elevated portable service process");',
                f"{inner}    }}",
                f"{inner}    Err(e) => {{",
                f"{inner}        clear_runtime_shmem_state();",
                f'{inner}        bail!("Failed to run elevated portable service process: {{}}", e);',
                f"{inner}    }}",
                f"{inner}}}",
                f"{indent}}}",
            ]
        )
        service = service.replace(
            direct_arm_match.group(0), elevated_arm + newline + direct_arm_match.group(0), 1
        )
    elif service.count("StartPara::DirectUac =>") != 1:
        raise RuntimeError("Could not patch the elevated portable-service launcher")

    SRC_PATH.write_text(source, encoding="utf-8")
    core_path.write_text(core_main, encoding="utf-8")
    service_path.write_text(service, encoding="utf-8")

if __name__ == "__main__":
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
    if os.environ.get("PRE_ELEVATE_SERVICE") == "true":
        apply_pre_elevate_service()
        print("Enabled Windows portable-service elevation by default")
    if applied_hbb:
        apply_hbb_config_override()
    if applied_source:
        apply_source_overrides()
    if applied_source or applied_hbb:
        print("Applied syscc repository-variable changes to the checked-out source")
