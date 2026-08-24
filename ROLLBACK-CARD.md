# 重构回滚速查卡

## 合并前已记录的事实
- 回滚目标 commit: aee52b9 (feat: add SGLang deployment artifacts)
- 合并 commit: 461c6b5 (refactor: deploy-2026 5-phase refactor merge)
- 合并后 pgrep 修复: e5ecc42 (fix: anchor SGLang/vllm-prod pgrep patterns)
- 当前 HEAD: e5ecc42
- 备份 tag: revert-to-pre-refactor -> 指向 aee52b9
- 回滚脚本: ~/deploy/ROLLBACK-REFACTOR.sh (chmod +x, 可直接运行)

## 最简回滚(3 条命令)
```
cd ~/deploy
git reset --hard revert-to-pre-refactor
systemctl --user daemon-reload
```

## 如果模型起不来了(按优先级)

### 场景1: 只是检测命令坏了(start.sh/systemd 没问题)
表现: vllm_fp8 start 能启动,但 qwen38 status 报错了
解决: 不需要回滚。start.sh 没改(零漂移),进程不受检测命令影响

### 场景2: 模型真起不来(start.sh或systemd单元被改了)
表现: vllm_fp8 start 报错 / 9070 没进程
解决:
1. systemctl --user start vllm-qwen38-fp8  (先恢复服务)
2. git checkout aee52b9 -- 文件路径 (恢复单元)
3. systemctl --user daemon-reload
4. systemctl --user restart vllm-qwen38-fp8
5. curl http://localhost:9070/v1/models  (验证)
6. git reset --hard (最后才回退代码)

### 场景3: 代理也挂了(15721)
systemctl --user start cc-switch-proxy
curl http://localhost:15721/health

## 关键事实
- start.sh 没改 -- 零漂移
- 只改了: 检测逻辑、CLI健壮性、TUI拆分、新增deploylib
- systemd路径没改,venv没动,权重没动,代理配置没动
- 最坏: git reset --hard, daemon-reload, 服务恢复
