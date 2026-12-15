"""部署文件一致性：host 网络 + HDIPTV_PORT，防回归到桥接 + ports/HOST_PORT。"""

from __future__ import annotations

import re
import unittest
from pathlib import Path


class DeployFilesTest(unittest.TestCase):
    ROOT = Path(__file__).resolve().parents[1]
    PUBLIC = (
        "docker-compose.yml",
        "docker-compose.hubei.yml",
        "docker-compose.build.yml",
    )

    def test_public_composes_use_host_and_port_env(self) -> None:
        for name in self.PUBLIC:
            text = (self.ROOT / name).read_text(encoding="utf-8")
            with self.subTest(file=name):
                self.assertRegex(text, r"(?m)^\s*network_mode:\s*host\s*$")
                self.assertNotRegex(
                    text, r"(?m)^\s*ports:\s*$",
                    "host 模式下不能同时保留 ports 段（无效且会误导）",
                )
                self.assertRegex(
                    text, r'(?m)^\s*HDIPTV_PORT:\s*"\$\{HDIPTV_PORT:-9797\}"\s*$'
                )
                self.assertNotIn("HOST_PORT", text, "旧变量 HOST_PORT 已废弃")
                self.assertIn("os.environ.get('HDIPTV_PORT'", text, "健康检查要跟随端口变量")

    def test_dockerfile_listens_on_env_port(self) -> None:
        text = (self.ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("HDIPTV_PORT=9797", text)
        self.assertIn("${HDIPTV_PORT:-9797}", text, "CMD 必须按环境变量监听，而不是写死 9797")
        self.assertIn("os.environ.get('HDIPTV_PORT'", text, "健康检查端口必须跟随变量")
        self.assertNotRegex(
            text, r"--port\s+9797\b", "启动命令不能把端口写死",
        )

    def test_env_example_uses_new_port_variable(self) -> None:
        text = (self.ROOT / ".env.example").read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^HDIPTV_PORT=9797\s*$")
        self.assertNotRegex(text, r"(?m)^HOST_PORT=", ".env.example 不应再出现旧变量赋值")

    def test_readme_yaml_blocks_match_host_network(self) -> None:
        text = (self.ROOT / "README.md").read_text(encoding="utf-8")
        blocks = re.findall(r"```yaml\n(.*?)```", text, re.S)
        compose_blocks = [b for b in blocks if "HDIPTV_SKIP_SOURCES" in b]
        self.assertEqual(len(compose_blocks), 2, "README 应有外省 / 湖北两份完整 YAML")
        for i, block in enumerate(compose_blocks):
            with self.subTest(block=i):
                self.assertIn("network_mode: host", block)
                self.assertNotRegex(block, r"(?m)^\s*ports:\s*$")
                self.assertIn('HDIPTV_PORT: "${HDIPTV_PORT:-9797}"', block)
                self.assertIn("os.environ.get('HDIPTV_PORT'", block)
                self.assertNotIn("HOST_PORT", block)


if __name__ == "__main__":
    unittest.main()
