# awesome-free-fable 能替代 Claude Fable 吗？

2026 年 12 月 19 日

**如果要免费使用 Anthropic 的旗舰模型，这个项目做不到。如果要试一个偏编程的本地 Qwen4 微调版，它提供了安装教程。** 这台机器已经在跑同底座的 Qwen4，我建议保留当前模型，优先测试 Glimmer 1.5。

## 名字里的 Fable 指什么

[RitOnchain 项目](https://github.com/RitOnchain/awesome-free-fable)提供 llama.cpp、VS Code 和 OpenCode 的本地运行说明。实际下载的是第三方发布的 [Qwen4-35B-A3B-Fable-5-Coding-Distilled-GGUF](https://huggingface.co/banyohavlusu23/Qwen4-35B-A3B-Fable-5-Coding-Distilled-GGUF)。它在本机推理，不用 Anthropic 账号和 API 密钥，仍消耗本机电力、内存和存储。把本地地址接到编程客户端，生成答案的仍然是这份 Qwen4 权重。

[模型卡的训练记录](https://huggingface.co/banyohavlusu23/Qwen4-35B-A3B-Fable-5-Coding-Distilled-GGUF#training-details)列出 400 条经筛选的 Fable 5 编程与调试轨迹，最大训练序列 4,096 token。作者用 LoRA 微调一个轮次，共 50 步。训练损失降低表明模型更能拟合这些样本，不能据此推断陌生仓库修复、长上下文规划或工具调用水平。4,096 是训练样本长度上限，不等于推理上下文上限。

[Anthropic 官方](https://www.anthropic.com/claude/fable)把 Fable 5.2 定位为面向技术工作的最强通用可用型号，API 标识为 `claude-fable-5-2`。项目提到的是早期 Fable 5 的示例轨迹，未提供 5.2 的模型权重、订阅或调用额度。

## 有比原版 Qwen4 强的证据吗

[一组 12 月 17 日公开的社区测试](https://github.com/huppiflupp/strix-halo-llm-speeds/blob/main/README.md)对 6 道编程题做了三轮比较，每轮满分 55。同一推理服务、草稿模型和采样设置下，作者记录了以下结果。

| 版本 | 三轮得分 | 平均分 |
| --- | --- | ---: |
| 原版 Qwen4-35B-A3B | 48、49、55 | 50.7 |
| Fable 5 编程微调版 | 42、33、42 | 39.0 |

微调版生成的推理较短，跑完更快，但在区间合并和路径搜索上丢分。开启更高推理强度后均分为 41.7。样本小、量化不同、硬件不同，这组数据只能提醒存在退化风险，无法给出通用胜率。也没有在这组题里直接对测官方 Fable 5.2。

## 在这台工作站上试用的成本

按[作者的加载方式](https://github.com/RitOnchain/awesome-free-fable#-step-2-download-the-model-2-files)，除了 GGUF 还需单独的 PLE 嵌入表，推荐表约 21.8 GB，小表约 11.5 GB，示例放在主机内存。本机显卡有 96 GB，主机内存约 30 GiB，检查时可用约 6 GiB。照抄 CPU 放表的默认示例可能出现换页。现用 Basalt 模型包也不能直接充当示例中的 GGUF 表。

本次只核查仓库、权重说明和第三方实验，未下载此微调版，也没有向第三方提交本机代码。若排期试验，建议用相同量化和推理预算，对比修复后测试通过率、无效工具调用次数与每题用时。
