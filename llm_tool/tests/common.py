from odoo.tests import common


class LLMToolCase(common.TransactionCase):
    """Base test case for llm.tool core functionality tests

    These tests focus on core tool functionality without relying on
    actual decorated methods. Integration tests with real @llm_tool
    decorated methods are in llm_tool_demo/tests/.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.LLMTool = cls.env["llm.tool"]

    def _share_cursor_with_access_checks(self):
        """Let user_permissions see the uncommitted test users.

        It reads a user's stores on a second cursor. Only the tests that need
        it call this: the advisory lock test needs a real second connection.
        """
        self.registry.enter_test_mode(self.cr)
        self.addCleanup(self.registry.leave_test_mode)
        self.registry.clear_cache()

    def _create_test_tool(self, **kwargs):
        """Helper to create a test tool with default values"""
        values = {
            "name": kwargs.get("name", "test_tool"),
            "description": kwargs.get("description", "Test tool description"),
            "implementation": kwargs.get("implementation", "function"),
        }
        values.update(kwargs)
        return self.LLMTool.create(values)
