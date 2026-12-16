"""테스트용 가짜 LLM: 정해 둔 답을 차례로 돌려준다(비용 0원)."""
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel


class FakeModel(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def fake_model(msgs):
    return FakeModel(messages=iter(msgs))
