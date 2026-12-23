import unittest
from unittest.mock import patch

import summarizer


class SummarizerProviderTest(unittest.TestCase):
    def test_qwen_is_the_default_provider(self):
        client = object()
        with (
            patch.object(summarizer, "load_config", return_value={}),
            patch.object(summarizer, "get_env", return_value="qwen-test-key"),
            patch.object(summarizer.openai, "OpenAI", return_value=client) as openai_client,
        ):
            instance = summarizer.Summarizer()

        self.assertEqual(instance.provider, "qwen")
        self.assertEqual(instance.model, "qwen-plus")
        self.assertEqual(instance.max_tokens, 4096)
        self.assertIs(instance.client, client)
        openai_client.assert_called_once_with(
            api_key="qwen-test-key",
            base_url="https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        )

    def test_repository_config_selects_opencode_go(self):
        config = summarizer.load_config()

        self.assertEqual(config["llm"]["provider"], "opencode-go")
        self.assertEqual(config["opencode-go"]["model"], "deepseek-v4.1-flash")
        self.assertEqual(
            config["opencode-go"]["base_url"],
            "https://opencode.ai/inference/go/openai/v1",
        )

    def test_opencode_go_configures_session_header_and_key(self):
        client = object()
        config = {"llm": {"provider": "opencode-go"}}
        with (
            patch.object(summarizer, "load_config", return_value=config),
            patch.object(summarizer, "get_env", return_value="go-test-key"),
            patch.object(summarizer.openai, "OpenAI", return_value=client) as openai_client,
        ):
            instance = summarizer.Summarizer()

        self.assertEqual(instance.provider, "opencode-go")
        self.assertEqual(instance.model, "deepseek-v4.1-flash")
        kwargs = openai_client.call_args.kwargs
        self.assertEqual(kwargs["api_key"], "go-test-key")
        self.assertEqual(kwargs["base_url"], "https://opencode.ai/inference/go/openai/v1")
        self.assertEqual(kwargs["default_headers"]["User-Agent"], "TrillionStack-YouTubeSummary/1.0")
        self.assertTrue(kwargs["default_headers"]["X-OpenCode-Session"])


if __name__ == "__main__":
    unittest.main()
