from enum import StrEnum


class EventType(StrEnum):
    USER_MESSAGE = "user_message"          # 用户消息
    ANNOTATION_FEEDBACK = "annotation_feedback"  # 用户对 SPEAK 的批注记录
    CLOCK_TICK = "clock_tick"              # 时钟 tick
    OBSERVATION_STATE = "observation_state"  # 观察状态
    SPEAK = "speak"                        # 说出来
    ASK = "ask"                            # 问用户
    REPLY_DISPOSITION = "reply_disposition"  # 本次等待结束，保留用户原文
    DEFERRED_REPLY_READY = "deferred_reply_ready"  # 已决定补回，进入持久投递
    THINK = "think"                        # 内心话（仅日志，不路由）
    MUTTER = "mutter"                      # 碎碎念
    INITIATE_CHAT = "initiate_chat"        # 搭话
    EMOTION_UPDATE = "emotion_update"      # 情感更新
    REFLECTION = "reflection"              # 反思
    BEHAVIOR_REFLECTION = "behavior_reflection"
    BEHAVIOR_PROGRESS = "behavior_progress"
    RESEARCH_PROGRESS = "research_progress"
    REFLECTION_DONE = "reflection_done"    # 反思完成（前端刷新文档、欲望与记录）
    MEMORY_CREATED = "memory_created"      # 记忆生成
    MEMORY_PROMOTED = "memory_promoted"    # 记忆升级（短期→长期）
    # 仅保留历史事件日志的反序列化兼容；不再生产或消费。
    SCENE_MEMORY_REQUESTED = "scene_memory_requested"
    DESIRE_GENERATED = "desire_generated"  # 欲望产生
    DESIRE_SATISFIED = "desire_satisfied"  # 欲望满足
    DESIRE_EXPIRED = "desire_expired"      # 欲望淘汰
    ACTIVITY_START = "activity_start"      # 活动开始
    ACTIVITY_PROGRESS = "activity_progress"  # 已提交的活动进度变化
    ACTIVITY_END = "activity_end"          # 活动结束
    ACTIVITY_INTERRUPTED = "activity_interrupted"  # 活动打断
    TASK_UPDATED = "task_updated"          # 委派任务状态变化
    READING_MUTTER = "reading_mutter"      # 陪读碎碎念
    READING_QUESTION = "reading_question"  # 陪读提问
    READING_ASSOCIATION = "reading_association"  # 陪读联想
    READING_PROGRESS = "reading_progress"  # 陪读进度同步


class Source(StrEnum):
    EXTERNAL = "external"                  # 外部
    INTERNAL = "internal"                  # 内部


class TickType(StrEnum):
    SCHEDULE_BLOCK_START = "schedule_block_start"  # 日程块开始
    DESIRE_EVAL = "desire_eval"            # 欲望评估
    MUTTER_CHECK = "mutter_check"          # 碎碎念检查
    INITIATE_CHAT_CHECK = "initiate_chat_check"  # 搭话检查
    SCHEDULED_INTERACTION_CHECK = "scheduled_interaction_check"
    REFLECTION_CHECK = "reflection_check"        # 反思检查（定时+积累门槛）


class ContextMode(StrEnum):
    FAST = "fast"                          # 快通道
    SLOW = "slow"                          # 慢通道


class InteractionKind(StrEnum):
    RESEARCH_QUESTION = "research_question"
    CHAT_ASK = "chat_ask"
    READING_QUESTION = "reading_question"
    INITIATE_CHAT = "initiate_chat"
    SCHEDULED = "scheduled"


class InteractionStatus(StrEnum):
    WAITING = "waiting"
    CLAIMED = "claimed"
    LATE_CLAIMED = "late_claimed"
    ANSWERED = "answered"
    EXPIRED = "expired"
    FAILED = "failed"


class UserIntent(StrEnum):
    QUESTION = "question"
    REQUEST = "request"
    SHARING = "sharing"
    EMOTIONAL_SUPPORT = "emotional_support"
    GREETING = "greeting"
    UNKNOWN = "unknown"


class EmotionCategory(StrEnum):            # 8 档，1:1 对应前端 sprites/ 与 expressions/
    NEUTRAL = "neutral"                    # 平静：valence≈0、arousal 低
    HAPPY = "happy"                        # 开心：valence+、arousal+
    SAD = "sad"                            # 难过：valence-、arousal 低
    ANGRY = "angry"                        # 生气：valence-、arousal+
    WORRIED = "worried"                    # 担忧：valence-、arousal 中高
    SHY = "shy"                            # 害羞：valence+、arousal 低
    SLEEPY = "sleepy"                      # 困倦：精力低（覆盖）
    THINKING = "thinking"                  # 思考：认知态（覆盖）


class DesireType(StrEnum):
    INTERACTION = "interaction"            # 互动
    EXPLORATION = "exploration"            # 探索
    CREATION = "creation"                  # 创造
    REST = "rest"                          # 休息


class ActivityType(StrEnum):
    READING = "reading"                    # 读书
    BROWSER_SURVEY = "browser_survey"      # 浏览器问卷
    FREE_EXPLORATION = "free_exploration"  # 自由探索
    CREATION = "creation"                  # 创作
    OBSERVE_USER = "observe_user"          # 观察用户
    IDLE_REFLECTION = "idle_reflection"    # 发呆(反思)
    REST = "rest"                          # 休息


class AssignedTaskType(StrEnum):
    WEB = "web"
    BOOK = "book"
    BROWSER_SURVEY = "browser_survey"
    CREATION = "creation"


class MemoryType(StrEnum):
    SHORT_TERM = "short_term"
    LONG_TERM = "long_term"


class MemoryKind(StrEnum):
    EPISODE = "episode"
    USER_PROFILE = "user_profile"
    KNOWLEDGE = "knowledge"
    READING = "reading"
    ACTIVITY = "activity"
    INTERACTION = "interaction"
    LESSON = "lesson"
    REFLECTION = "reflection"


class MemoryEdgeKind(StrEnum):
    SEMANTIC = "semantic"
    ENTITY = "entity"
    KEYWORD = "keyword"
    TEMPORAL = "temporal"
    SAME_TOPIC = "same_topic"
    ELABORATES = "elaborates"
    CONTRASTS = "contrasts"
    CAUSES = "causes"
    UPDATES_PREFERENCE = "updates_preference"
    USER_PROFILE_LINK = "user_profile_link"


class ReadingDrive(StrEnum):            # 阅读冲动 5 驱动
    MOTIVATION = "motivation"                       # 动力 → 精力
    CURIOSITY = "curiosity"                         # 好奇 → 探索欲
    BOREDOM = "boredom"                             # 无聊 → 互动欲
    EMPATHY_BIAS = "empathy_bias"                   # 共鸣倾向 → 段落情感与人物
    ASSOCIATIVE_DRIVE = "associative_drive"          # 记忆联想 → 联想密度


class ReadingBehavior(StrEnum):         # 阅读冲动 5 复合行为
    QUESTION_KNOWLEDGE = "question_knowledge"        # 知识型提问
    QUESTION_PERSONAL = "question_personal"          # 私人型提问
    QUESTION_REFLECTIVE = "question_reflective"      # 反思型提问
    QUOTE_QUESTION = "quote_question"                # 划线提问
    ASSOCIATE = "associate"                          # 记忆联想


class DesireStatus(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    AWAITING_REPLY = "awaiting_reply"
    SATISFIED = "satisfied"
    EXPIRED = "expired"
    SUPPRESSED = "suppressed"


class ActivityStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    ABANDONED = "abandoned"
    COMPLETED = "completed"
    INCOMPLETE = "incomplete"


class AssignedTaskStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class EnergyState(StrEnum):
    ENERGETIC = "energetic"
    OKAY = "okay"
    TIRED = "tired"
    EXHAUSTED = "exhausted"
    DRAINED = "drained"


class SearchMode(StrEnum):                 # 记忆检索三层；内部层标签，不在公开签名暴露
    KEYWORD = "keyword"
    VECTOR = "vector"
    ASSOCIATION = "association"


# 可量化目标动作，完成判定为纯函数须 switch 这些值
class GoalAction(StrEnum):
    READ = "read"
    WRITE = "write"
    OBSERVE = "observe"
    CONVERSE = "converse"
    REST = "rest"


class BoundaryResult(StrEnum):          # 陪读章末/整本读完判定
    NONE = "none"                       # 非边界
    CHAPTER_END = "chapter_end"         # 章末（下一段是新章标题）
    BOOK_FINISHED = "book_finished"     # 整本读完（nyx_position == total）
