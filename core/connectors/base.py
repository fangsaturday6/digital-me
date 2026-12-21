"""连接器：一个来源或动作提供方。框架只通过这些方法和它打交道，不关心底下是哪个系统。"""

RISK_READ, RISK_INTERNAL, RISK_EXTERNAL = 0, 1, 2
RISK_NAMES = {RISK_READ: "只读", RISK_INTERNAL: "内部可撤回", RISK_EXTERNAL: "对外或不可撤回"}


class Connector:
    name = ""
    actions = ()    # 能做的动作名
    notes = ""      # 这个来源特有的、要告诉模型的注意事项（旧分拣用，按它的输出格式写的）
    facts = ""      # 这个来源的事实说明（分拣 run 用）：只讲是什么、有什么坑，不替模型定怎么做
    app = "企微"    # 这个来源的消息本人平时在哪里看、在哪里回
    talk_say = True # False：办理对话里发话要写明收件人
    send_files = False  # True：act 能带附件（files=）
    long = False    # True：一个会话很长，分拣时整段分块看完（会议）
    replies = True  # False：这个来源只出待办，分拣时不判断回复
    pseudo_senders = ()   # 不是人的发言人（比如"会议纪要"），不算对话里的人
    distill = True        # False：这个来源的待办不参与沉淀（不算"未归类"，不拿去建技能）

    def people(self, row):
        """这条消息正文里提到的、该算作对话参与者的人名。默认没有。"""
        return set()

    def pull(self, con, now, log):
        """拉新消息入库，返回错误列表。"""
        return []

    def refresh(self, con, channel, since, now, log):
        """自动发送前补拉这个渠道 since 之后的消息，返回错误列表。不支持就算没拉成，不自动发。"""
        return ["这个来源不支持发送前补拉"]

    def explain(self, errors):
        """把错误翻成给本人看的一句话。"""
        return "部分消息没拉到，下一轮补" if errors else ""

    def relevant(self, row):
        """这条消息所在的会话需不需要分拣。"""
        return True

    def label(self, conv, channel, rows):
        """返回 (标题, 位置)。"""
        return conv, channel

    def reply_to(self, conv, channel, title):
        """能直接回复时返回收件人，否则返回空串。"""
        return ""

    def only_at_me(self, channel):
        """这个渠道里是不是只有明确 @ 本人的话才算本人的事（群聊）。"""
        return False

    def direct(self, channel):
        """这个渠道是不是一对一私聊：对方找本人办事，列待办的同时也要先回一句。"""
        return False

    def risk(self, action, item):
        return RISK_EXTERNAL

    def act(self, action, con, item, text):
        raise NotImplementedError(action)

    def track(self, ext_id):
        """查一次已发动作的状态；查不到返回 None。"""
        return None
