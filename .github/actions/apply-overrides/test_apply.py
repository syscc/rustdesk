import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().with_name("apply.py")
COMMON_SOURCE = '''pub fn load_custom_client() {
    #[cfg(debug_assertions)]
    if let Ok(data) = std::fs::read_to_string("./custom.txt") {
        read_custom_client(data.trim());
        return;
    }
    let Some(path) = std::env::current_exe().map_or(None, |x| x.parent().map(|x| x.to_path_buf()))
    else {
        return;
    };
    let path = path.join("custom.txt");
    if path.is_file() {
        let Ok(data) = std::fs::read_to_string(&path) else {
            return;
        };
        read_custom_client(&data.trim());
    }
}

fn get_api_server_(api: String, custom: String) -> String {
    if !api.is_empty() {
        return api;
    }
    let s0 = get_custom_rendezvous_server(custom);
    if !s0.is_empty() {
        return format!("http://{}", s0);
    }
    "https://api.example.invalid".to_owned()
}
'''
CORE_SOURCE = '''fn core_main() {
    #[cfg(windows)]
    if !crate::platform::is_installed()
        && args.is_empty()
        && (config::LocalConfig::get_option("pre-elevate-service") == "Y")
    {
        use crate::portable_service::client;
        if let Err(e) = client::start_portable_service(client::StartPara::Direct) {
            log::error!("Failed to start portable service: {:?}", e);
        }
    }
}
'''
PORTABLE_SERVICE_SOURCE = '''    pub enum StartPara {
        Direct,
        Logon(String, String),
    }

    fn launch() {
        match para {
            StartPara::Direct => {
                match crate::platform::run_background(
                    &std::env::current_exe()?.to_string_lossy().to_string(),
                    &portable_service_arg,
                ) {
                    Ok(true) => {}
                }
            }
        }
    }
'''
HBB_SOURCE = '''pub const RENDEZVOUS_SERVERS: &[&str] = &["upstream.example.invalid"];
    pub static ref PROD_RENDEZVOUS_SERVER: RwLock<String> = RwLock::new("".to_owned());
pub const RS_PUB_KEY: &str = "upstream-public-key";
'''
MARKER = "// syscc pre-elevate-service default"


class ApplyOverridesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.common = self.write("src/common.rs", COMMON_SOURCE)
        self.core = self.write("src/core_main.rs", CORE_SOURCE)
        self.hbb = self.write("libs/hbb_common/src/config.rs", HBB_SOURCE)
        self.service = self.write("src/server/portable_service.rs", PORTABLE_SERVICE_SOURCE)

    def write(self, relative_path, text):
        path = self.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def run_apply(self, overrides=False, elevate=False, **settings):
        env = {name: os.environ[name] for name in ("PATH", "SYSTEMROOT") if name in os.environ}
        env.update(
            GITHUB_WORKSPACE=str(self.root),
            APPLY_SYSCC_OVERRIDES=str(overrides).lower(),
            PRE_ELEVATE_SERVICE=str(elevate).lower(),
        )
        if overrides:
            env.update(SERVER_DOMAIN="custom.example.invalid", SERVER_PUBLIC_KEY="test-public-key")
        env.update(settings)
        return subprocess.run(
            [sys.executable, str(SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_disabled_does_not_touch_source_or_require_supported_source(self):
        self.core.unlink()
        result = self.run_apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.common.read_text(encoding="utf-8"), COMMON_SOURCE)
        self.assertEqual(self.hbb.read_text(encoding="utf-8"), HBB_SOURCE)

    def test_pre_elevate_forces_local_setting_and_requests_uac(self):
        result = self.run_apply(elevate=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        source = self.common.read_text(encoding="utf-8")
        self.assertIn("config::OVERWRITE_LOCAL_SETTINGS", source)
        self.assertIn('.insert("pre-elevate-service".to_string(), "Y".to_string());', source)
        self.assertEqual(source.count(MARKER), 1)
        self.assertIn("StartPara::DirectUac", self.core.read_text(encoding="utf-8"))
        self.assertIn("StartPara::DirectUac =>", self.service.read_text(encoding="utf-8"))
        self.assertIn("crate::platform::run_uac(", self.service.read_text(encoding="utf-8"))
        self.assertEqual(self.hbb.read_text(encoding="utf-8"), HBB_SOURCE)

    def test_all_permissions_and_p2p_are_default_enabled(self):
        result = self.run_apply(overrides=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        source = self.common.read_text(encoding="utf-8")
        self.assertIn('defaults.insert("access-mode".to_string(), "full".to_string());', source)
        for key in (
            "enable-keyboard", "enable-clipboard", "enable-file-transfer", "enable-audio",
            "enable-camera", "enable-terminal", "enable-tunnel", "enable-remote-restart",
            "enable-record-session", "enable-privacy-mode", "allow-remote-config-modification",
            "direct-server", "enable-tcp-punch", "enable-udp-punch", "enable-ipv6-punch", "enable-webrtc",
        ):
            if key == "allow-remote-config-modification":
                self.assertIn(f'"{key}".to_string(),', source)
            else:
                self.assertIn(f'defaults.insert("{key}".to_string(), "Y".to_string());', source)


    def test_api_server_is_internal_fallback_not_a_visible_default_setting(self):
        result = self.run_apply(overrides=True, API_SERVER="https://api.example.invalid")
        self.assertEqual(result.returncode, 0, result.stderr)
        source = self.common.read_text(encoding="utf-8")
        self.assertNotIn('defaults.insert("api-server"', source)
        self.assertEqual(source.count('"https://api.example.invalid".to_owned()'), 1)
        self.assertNotIn("let s0 = get_custom_rendezvous_server(custom);", source)

    def test_enabled_is_idempotent(self):
        first = self.run_apply(elevate=True)
        self.assertEqual(first.returncode, 0, first.stderr)
        source = self.common.read_bytes()
        core = self.core.read_bytes()
        service = self.service.read_bytes()
        second = self.run_apply(elevate=True)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(self.common.read_bytes(), source)
        self.assertEqual(self.core.read_bytes(), core)
        self.assertEqual(self.service.read_bytes(), service)

    def test_rejects_unsupported_source_before_writing(self):
        self.core.write_text('fn core_main() {}\n', encoding="utf-8")
        result = self.run_apply(elevate=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Selected source does not support pre-elevate-service", result.stderr)
        self.assertEqual(self.common.read_text(encoding="utf-8"), COMMON_SOURCE)

    def test_rejects_ambiguous_loader_before_writing(self):
        source = COMMON_SOURCE + "\npub fn load_custom_client() {\n}\n"
        self.common.write_text(source, encoding="utf-8")
        result = self.run_apply(elevate=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Expected exactly one custom-client loader", result.stderr)
        self.assertEqual(self.common.read_text(encoding="utf-8"), source)

    def test_rejects_incomplete_existing_patch(self):
        source = COMMON_SOURCE.replace("pub fn load_custom_client() {", "pub fn load_custom_client() {\n    " + MARKER)
        self.common.write_text(source, encoding="utf-8")
        result = self.run_apply(elevate=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("pre-elevate-service override validation failed", result.stderr)
        self.assertEqual(self.common.read_text(encoding="utf-8"), source)

    def test_existing_overrides_and_elevation_can_be_combined_or_left_disabled(self):
        result = self.run_apply(overrides=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        source = self.common.read_text(encoding="utf-8")
        self.assertEqual(source.count("// syscc custom settings from repository variables"), 2)
        self.assertIn('defaults.insert("access-mode".to_string(), "full".to_string());', source)
        self.assertIn('defaults.insert("direct-server".to_string(), "Y".to_string());', source)
        self.assertNotIn('allow-hide-cm', source)
        self.assertIn('pub const RENDEZVOUS_SERVERS: &[&str] = &["custom.example.invalid"];', self.hbb.read_text(encoding="utf-8"))
        self.assertIn('pub static ref PROD_RENDEZVOUS_SERVER: RwLock<String> = RwLock::new("custom.example.invalid".to_owned());', self.hbb.read_text(encoding="utf-8"))
        result = self.run_apply(overrides=True, elevate=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        source = self.common.read_text(encoding="utf-8")
        self.assertEqual(source.count(MARKER), 1)
        self.assertNotIn('allow-hide-cm', source)
        self.assertNotIn('ALLOW_REMOTE_CONFIG_MODIFICATION', source)

    def test_api_fallback_is_replaced_and_defaults_are_added(self):
        result = self.run_apply(overrides=True, API_SERVER='https://new.invalid')
        self.assertEqual(result.returncode, 0, result.stderr)
        source = self.common.read_text()
        self.assertIn('"https://new.invalid".to_owned()', source)
        self.assertIn('defaults.insert("access-mode".to_string(), "full".to_string());', source)
        self.common.write_text(COMMON_SOURCE * 2)
        result = self.run_apply(overrides=True, API_SERVER='https://new.invalid')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.common.read_text(), COMMON_SOURCE * 2)

    def test_fixed_password_tracks_variable_presence_on_existing_snapshot_blocks(self):
        result = self.run_apply(overrides=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.run_apply(overrides=True, FIXED_PASSWORD="blocked")
        self.assertEqual(result.returncode, 0, result.stderr)
        source = self.common.read_text()
        self.assertIn('hard_settings.insert("password".to_string(), "blocked".to_string());', source)
        self.assertIn('"verification-method".to_string(),', source)
        self.assertIn('"use-permanent-password".to_string(),', source)
        self.assertIn("config::OVERWRITE_SETTINGS.write().unwrap()", source)
        self.assertEqual(source.count("// syscc custom settings from repository variables"), 2)
        result = self.run_apply(overrides=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('hard_settings.insert("password".to_string(), "blocked".to_string());', self.common.read_text())
        self.assertNotIn("config::OVERWRITE_SETTINGS.write().unwrap()", self.common.read_text())
    def test_unsafe_or_incomplete_configuration_stops_the_build(self):
        for settings in ({'SERVER_PUBLIC_KEY': ''}, {'SERVER_DOMAIN': ''}, {'SYSCC_DISTRIBUTION': 'true'}):
            with self.subTest(settings=settings):
                result = self.run_apply(overrides=True, **settings)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.hbb.read_text(), HBB_SOURCE)
                self.assertEqual(self.common.read_text(), COMMON_SOURCE)

if __name__ == "__main__":
    unittest.main()
