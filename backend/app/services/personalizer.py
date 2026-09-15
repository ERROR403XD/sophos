"""用户偏好接续训练（M6 实现）。

设计（docs/ARCHITECTURE.md §3.6、ADR-008）：
- 样本：identity 级 —— X = mean_embedding + base_score + quality；
  Y = 用户评分映射 0-100（score: (v-1)/9*100；thumbs: up/down 映射 M6 定稿）
- 同一 identity 多次评分取最新；两种 type 合并规则 M6 定稿
- 模型：Ridge / 2 层 MLP（scikit-learn，CPU 秒级）；样本 <20 不发布
- 版本化：data/models/personalizer/v{n}.joblib + meta.json（n_samples/mae/r2）
- 启用/回滚：kv_setting.active_pers_model；启用后批量重算 personalized_score
  与 video_score（滚动更新）
- 触发：WebUI 手动按钮 + 每新增 SOPHOS_AUTO_TRAIN_EVERY 条评分自动

规划接口：
    def build_training_set(session) -> tuple[np.ndarray, np.ndarray]
    def train() -> TrainReport                  # 训练+评估+落盘新版本
    def activate(version: str) -> None
"""
