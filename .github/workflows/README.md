# GitHub Actions

项目使用 `master` 分支，并将同一份 amd64/arm64 镜像发布到 Docker Hub 的 `aethersailor/rule-bot` 和 GitHub Container Registry 的 `ghcr.io/aethersailor/rule-bot`。

`Build and Push Docker Image` 在 `master` 更新、推送 `vMAJOR.MINOR.PATCH` 标签或手动触发时构建并发布镜像。`master` 发布 `latest`，版本标签发布去掉 `v` 前缀的版本号，例如 `v0.2.0` 对应 `0.2.0`。发布前确认分支或标签仍指向本次提交，避免旧任务覆盖新镜像；发布后清理 Docker Hub 的非标准标签和 GHCR 中未被有效镜像引用的旧对象。

维护者按改动范围验证功能。CodeQL 工作流扫描 Python 和 GitHub Actions，扫描结果不作为自动合并或镜像发布的门禁。

`Dependabot auto-merge` 在 Dependabot PR 新建、更新、重新打开或转为待合并状态时运行，也支持手动触发。定时任务每 6 小时扫描一次。自动合并包含 patch、minor 和 major 更新。

工作流筛选作者为 `dependabot[bot]`、目标分支为 `master` 的开放 PR，读取当前 head SHA，并使用该 SHA 请求 squash 合并。某个 PR 合并失败后，工作流会继续尝试其他 PR，并报告本次失败。变更文件列表用于选择合并后的工作流。

Dependabot 按周检查 GitHub Actions、Python 运行依赖和 Docker 基础镜像。每个生态的更新分别分组，包含主版本升级。合并完成后显式触发 Docker 发布，因为使用 `GITHUB_TOKEN` 合并产生的 push 事件不会自动启动普通 push 工作流。[GitHub 工作流触发说明](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow)

`Sync Docker Hub Description` 在 `master` 的 `.github/DOCKERHUB_DESCRIPTION.md` 变化后同步 Docker Hub 说明，也支持手动触发。详细部署说明以 README 和 Wiki 为准。

工作流引用的 Actions 固定到 commit SHA，并保留主版本注释供 Dependabot 识别和更新。
