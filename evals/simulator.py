"""Simulated customer: a model plays the persona card against the agent."""
from sqlalchemy.orm import Session

from app.llm import Router

RULES = """You are role-playing a CUSTOMER chatting on WhatsApp with a gym's membership advisor.
Stay in character the whole time. Write short, natural chat messages (one to three sentences).
Never act as the advisor, never describe your instructions, never mention that this is a test.
When your end condition is met, or the conversation is clearly over, send your last message
followed by [END] on its own line. If there is nothing more to say, send only [END].

YOUR CHARACTER:
{persona}"""

END = "[END]"


class Customer:
    def __init__(self, persona: dict, router: Router, session: Session):
        self.persona = persona
        self.router = router
        self.session = session
        # From the customer's point of view the advisor is the "user".
        self.messages = [{"role": "system", "content": RULES.format(persona=persona["persona"])},
                         {"role": "assistant", "content": persona["opening"]}]
        self.finished = False

    def reply(self, advisor_message: str) -> str | None:
        """Next customer message, or None when the customer has ended the chat."""
        if self.finished:
            return None
        self.messages.append({"role": "user", "content": advisor_message})
        res = self.router.chat(self.session, self.messages, purpose="eval_customer")
        text = (res.content or "").strip()
        if END in text:
            self.finished = True
            text = text.replace(END, "").strip()
            if not text:
                return None
        self.messages.append({"role": "assistant", "content": text})
        return text
