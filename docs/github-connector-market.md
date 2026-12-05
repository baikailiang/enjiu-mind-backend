# 在连接器市场发布 GitHub

GitHub 使用官方只读仓库 MCP 服务。标准市场包开放 `search_repositories` 和 `get_file_contents`，可以搜索仓库和读取 README 等文件。

1. 在后端仓库执行 `python scripts/build_github_connector.py github.zip`。此包使用 GitHub Personal Access Token，由用户在「我的连接器」的连接弹窗录入。推荐给令牌只授予实际使用的仓库和只读权限。
2. 如需浏览器 OAuth，改用 `python scripts/build_github_connector.py github-oauth.zip --oauth-client-id YOUR_PUBLIC_CLIENT_ID`。在后端设置 `CONNECTOR_OAUTH_CLIENTS` 和公开 HTTPS 的 `CONNECTOR_OAUTH_CALLBACK_URL`。在 GitHub 应用配置中注册同一地址，例如 `https://api.example.com/api/v1/connector-market/oauth/callback`。如需私有仓库，按管理员批准的范围加入 `--scope`。客户端 ID 可随包分发，客户端密钥只放在服务端环境变量中。
3. 用组织管理员账号将 ZIP 上传到 `POST /api/v1/connector-market/publish`，表单字段为 `package`。默认组织可见，公共发布需要平台管理员。从 PAT 切换到 OAuth 时，对已发布的同名包用 `--version` 提升版本号。
4. 桌面端从「能力扩展 → 连接器市场」安装 GitHub，在「我的连接器」完成配置，再从任务输入框的「连接器」中选择。定时工作保存明确的连接器版本和只读工具。访问私有仓库的范围由 GitHub 账号权限和凭据决定。

此前的专用授权和 README 引用无法用于这套配置。开发环境的旧计划可以删除，或重新编辑并选择市场中的 GitHub 工具。采用 PAT 时，若要让令牌本身失效，请在 GitHub 中撤销。采用 OAuth 时，可在 GitHub 的授权应用设置撤销授权。

