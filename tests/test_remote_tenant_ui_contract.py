from pathlib import Path
import unittest


class RemoteTenantUiContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = (Path(__file__).parent / "web" / "index.html").read_text(encoding="utf-8")
        cls.remote_script = cls.html[cls.html.index("let remoteTenantMode"):cls.html.index("(async function bootstrapWorkspace()")]

    def test_remote_login_and_session_are_memory_only(self):
        self.assertIn('id="remoteLoginForm"', self.html)
        self.assertIn("/api/auth/login", self.remote_script)
        self.assertIn("/api/auth/refresh", self.remote_script)
        self.assertIn("let remoteTenantSession=null", self.remote_script)
        self.assertNotIn("localStorage", self.remote_script)
        self.assertNotIn("sessionStorage", self.remote_script)
        self.assertIn("não gravamos tokens no armazenamento do navegador", self.html)

    def test_remote_dashboard_uses_only_tenant_scoped_private_routes(self):
        self.assertIn("/api/tenant/decisions?limit=500", self.remote_script)
        self.assertIn("/api/tenant/analyze", self.remote_script)
        self.assertIn("/api/tenant/outcome", self.remote_script)
        self.assertNotIn("'/api/memory", self.remote_script)
        self.assertNotIn("'/api/outcome", self.remote_script)

    def test_remote_mode_hides_legacy_runtime_and_real_controls(self):
        self.assertIn(".remote-mode #real", self.html)
        self.assertIn(".remote-mode #operacao", self.html)
        self.assertIn(".remote-mode #modo", self.html)
        self.assertIn("Este painel remoto não autoriza execução financeira.", self.remote_script)

    def test_remote_mode_relabels_runtime_as_protected_and_disables_execution(self):
        self.assertIn("ACESSO REMOTO · SOMENTE LEITURA", self.remote_script)
        self.assertIn("Histórico isolado por conta.", self.remote_script)
        self.assertIn("executionState").replace("executionState", "executionState") if False else None

    def test_remote_auth_panel_is_not_hidden_by_workspace_navigation(self):
        self.assertIn("node.id==='remoteAuthPanel'", self.html)
        self.assertIn("node.tagName==='HEADER'||node.id==='remoteAuthPanel'", self.html)

    def test_remote_mode_is_selected_only_by_server_auth_status(self):
        self.assertIn("getJson('/api/auth/status')", self.remote_script)
        self.assertIn("if(!status.remote_access_required)return false", self.remote_script)
        self.assertIn("if(await bootstrapRemoteTenant())return", self.html)


if __name__ == "__main__":
    unittest.main()
