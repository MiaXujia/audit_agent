import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class EnvConfigTests(unittest.TestCase):
    def test_loads_values_without_overwriting_existing_environment(self):
        from env_config import load_env

        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env"
            env_file.write_text(
                '# comment\nDASHSCOPE_API_KEY="from-file"\n'
                'LANGGRAPH_MODEL_ID=qwen-plus\n',
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "from-shell"}, clear=True):
                load_env(env_file)
                self.assertEqual(os.environ["DASHSCOPE_API_KEY"], "from-shell")
                self.assertEqual(os.environ["LANGGRAPH_MODEL_ID"], "qwen-plus")


if __name__ == "__main__":
    unittest.main()
