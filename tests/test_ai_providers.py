import json
import subprocess
import unittest

from campus_brief.ai import (
    CliAgentClient,
    FallbackTranslator,
    OpenAICompatClient,
    build_translator,
)


class TestAiProviders(unittest.TestCase):
    def test_openai_compat_client(self):
        calls = []

        def fake_transport(url, headers, body):
            calls.append((url, headers, json.loads(body.decode("utf-8"))))
            resp = {"choices": [{"message": {"content": '```json\n{"title_vi": "Xin chào"}\n```'}}]}
            return 200, json.dumps(resp).encode("utf-8")

        client = OpenAICompatClient(
            "https://openrouter.ai/api/v1",
            api_key="sk-test",
            model="meta-llama/llama-3.3-70b-instruct:free",
            transport=fake_transport,
        )
        out = client.ask("Dịch giúp", system="Trả JSON")
        self.assertEqual(json.loads(out), {"title_vi": "Xin chào"})
        self.assertEqual(calls[0][0], "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(calls[0][1]["Authorization"], "Bearer sk-test")

    def test_cli_agent_client(self):
        def fake_run(argv, **kwargs):
            self.assertEqual(argv, ["claude", "-p"])
            self.assertIn("Dịch câu này", kwargs["input"])
            return subprocess.CompletedProcess(argv, 0, stdout='{"ok": true}', stderr="")

        client = CliAgentClient("claude -p", run_fn=fake_run)
        self.assertEqual(json.loads(client.ask("Dịch câu này")), {"ok": True})

    def test_fallback_order_and_build_translator(self):
        class Broken:
            enabled = True

            def ask(self, *_a, **_kw):
                raise RuntimeError("boom")

        class Good:
            enabled = True

            def ask(self, *_a, **_kw):
                return '{"title_vi": "OK"}'

        fb = FallbackTranslator([Broken(), Good()])
        self.assertEqual(json.loads(fb.ask("hi")), {"title_vi": "OK"})

        self.assertIsNone(build_translator({}))
        tr = build_translator({
            "GROQ_API_KEY": "gsk_test",
            "OPENAI_BASE_URL": "http://127.0.0.1:11434/v1",
            "OPENAI_MODEL": "qwen2.5:7b",
            "AI_CLI_CMD": "claude -p",
        })
        self.assertIsInstance(tr, FallbackTranslator)
        self.assertEqual(len(tr.providers), 3)


if __name__ == "__main__":
    unittest.main()
