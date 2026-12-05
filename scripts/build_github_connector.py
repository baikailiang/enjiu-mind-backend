"""Build the GitHub connector ZIP for the standard connector market."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--version", default="1.0.0")
    parser.add_argument("--oauth-client-id", help="GitHub OAuth App client ID. Omit to use a PAT.")
    parser.add_argument("--scope", action="append", default=[], help="Extra OAuth scope; repeat as needed.")
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}", args.version):
        parser.error("version must be x.y.z")
    if args.scope and not args.oauth_client_id:
        parser.error("--scope requires --oauth-client-id")
    auth = {"type": "api-key", "header": "Authorization", "valueTemplate": "Bearer ${api_key}"}
    if args.oauth_client_id:
        auth = {
            "type": "oauth",
            "authorizeUrl": "https://github.com/login/oauth/authorize",
            "tokenUrl": "https://github.com/login/oauth/access_token",
            "clientId": args.oauth_client_id,
            "scopes": args.scope,
            "header": "Authorization",
            "valueTemplate": "Bearer ${access_token}",
        }
    plugin = {
        "name": "github",
        "version": args.version,
        "description": "搜索 GitHub 仓库，读取仓库内容与 README。",
        "extensions": {
            "ai.enjiu": {
                "displayName": "GitHub",
                "category": "开发工具",
                "auth": auth,
                "allowedTools": ["search_repositories", "get_file_contents"],
                "scheduledReadOnly": True,
            },
        },
    }
    mcp = {
        "mcpServers": {
            "github": {
                "type": "streamable-http",
                "url": "https://api.githubcopilot.com/mcp/x/repos/readonly",
            },
        },
    }
    with ZipFile(args.output, "x", ZIP_DEFLATED) as bundle:
        for name, content in (("plugin.json", plugin), ("mcp.json", mcp)):
            bundle.writestr(name, json.dumps(content, ensure_ascii=False).encode("utf-8"))
    print(args.output)


if __name__ == "__main__":
    main()

