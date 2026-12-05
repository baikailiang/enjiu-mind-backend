# 共享项目的仓库执行器

部署协作 API 前应用数据库迁移 `0101_collab_task_files` 和 `0102_collab_repository`。项目文件引用使用现有对象存储、工作流文档校验和 Docling。共享会话在每轮固定文件 ID，读取前重新校验权限。每个文件最多 8 MB，每轮最多 8 份，按 6000 字符提取正文并标记截断。

仓库功能由独立工作进程消费数据库队列。API 和工作进程须连同一个数据库，并配置相同的 `COLLAB_REPO_RUNNER_IMAGE`、`COLLAB_REPO_MODEL_URL` 和 `COLLAB_REPO_MODEL_NAME`。模型 URL 指向管理员批准的 OpenAI 兼容 `chat/completions` 地址。模型密钥只在工作进程配置。绑定仓库、发起任务和查看交付需要后端保管的 GitHub OAuth 连接及对应仓库访问权。

在具备 Docker 的专用执行节点从后端仓库运行以下命令。

```bash
docker build -f deploy/collab-repo-worker.Dockerfile -t enjiu/collab-repo-worker:1 .
python -m app.services.collab_repo_service
```

API 节点无需 Docker。执行节点用独立的非 root 容器检出工作树，禁用网络和宿主挂载。用户预先声明至多 8 个可编辑文本路径，任务可选运行 Python `unittest`。容器启动失败时任务结束并显示错误。配置变更前应先运行隔离仓库验收。

草稿 PR 需要在 API 节点设置 `COLLAB_REPO_GITHUB_APP_ID` 和 `COLLAB_REPO_GITHUB_APP_KEY_FILE`，并在目标仓库安装具有 Contents write 和 Pull requests write 权限的 App。发布时仍检查确认人在 GitHub 的推送权限，凭据仅用于批准的仓库操作。已审阅的 diff 摘要固定提交内容，目标分支改变时需重新执行任务。
