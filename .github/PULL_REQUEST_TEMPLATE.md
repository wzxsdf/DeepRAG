## 改动说明 / What & Why

<!-- 一两句话: 改了什么, 为什么(对应issue: Fixes #N) -->

## 类型 / Type

- [ ] feat 新功能
- [ ] fix 缺陷修复
- [ ] perf 性能
- [ ] docs 文档
- [ ] refactor/chore 重构与杂项

## 验证 / Verification

<!-- 怎么证明改动是对的: 单测/脚本输出/手动步骤 -->

- [ ] `python -m pytest tests -q` 通过
- [ ] `ruff check --select E9,F src apps` 干净
- [ ] 涉及前端: `cd web && npm run build` 通过
- [ ] 涉及检索/生成行为变更: 附 golden 消融对照(`scripts/run_w2_eval.py`, 改动前后各一轮, 以 ±std 判断)

## 诚实注记 / Honest notes

<!-- 负面结果、已知取舍、未覆盖的场景 — 本项目把评测当一等公民, 负面结论同样有价值 -->
