# 贡献指南 / Contributing

感谢关注 DeepRAG！无论 issue、文档修正还是代码 PR 都欢迎。开始前请先看 [README](README.md) 与 [Roadmap](README.md#-roadmap)——标注未勾选的方向都是好的切入点；拿不准可以先开 issue 讨论。

## 环境搭建 / Setup

```bash
git clone https://github.com/wzxsdf/DeepRAG && cd DeepRAG
docker compose up -d                    # MySQL / Redis / Qdrant
pip install -e . && (cd web && npm install)
cp .env.example .env                    # 填 LLM/embedding/JWT_SECRET; OSS 可留空(local后端)
deeprag init-db                         # 建表(幂等; 等价 python scripts/init_mysql.py)
bash start.sh                           # 后端:8000 + 前端:5173
```

跑通最小链路：打开 http://localhost:5173 注册 → 欢迎页点示例问题（需 `SEED_DEMO=true` 或自行入库）。

## 提交前检查 / Before you PR

```bash
python -m pytest tests -q               # 单元测试(不依赖外部服务)
ruff check src apps tests               # lint(CI同口径: pyproject项目规则)
cd web && npm run build                 # 涉及前端时
```

## 项目纪律 / Project conventions

1. **评测当一等公民**：改了检索/生成链路的行为，请跑 `deeprag eval run` 出改动前后对照（judge 为独立异模型口径），把数字写进 PR。**负面结果也照收**——`docs/trials/` 里一半的价值在被证伪的结论上。
2. **诚实报告**：指标波动报区间不报单点；没验证过的开关默认关断（见 memory 系列开关）；不确定就写进 PR 模板的"诚实注记"。
3. **配置集中**：新配置进 `src/core/config.py` 的 Settings，不散落 `os.getenv`。
4. **仓库层手写 SQL**：数据访问走 `src/storage/repositories.py`，不引 ORM。
5. **提交信息**：conventional commits + 中文详述（参考 `git log` 既有风格），一个逻辑变更一个提交。
6. **可复用的操作做成 `deeprag` 子命令**：放 `src/cli/`，零新增依赖、子命令内惰性 import（保持 `deeprag --help` 秒开），逻辑写成可离线单测的函数；一次性的联调脚本才放 `scripts/`。

## Issue / PR 流程

- Issue：用模板；安全漏洞不开公开 issue。
- PR：模板四项勾完；保持 diff 可评审（不夹带格式化噪声）；CI 全绿后等 review。
- 新手友好：`good first issue` 标签的 issue 是入门位，认领时留言即可。
