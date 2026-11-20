"""Persona prompt building for persona-LLM roleplay.

Defaults live here (single source of truth for workers and admin preview).

The three shared blocks (How You Behave, How You Type, How You Leave) are the
default learner-realism rules. They are stated as prohibitions and reused on the
first turn and every later turn so the base prompt and the turn instructions
cannot contradict each other. A tidy summarising sign-off is the usual giveaway
that the learner is an LLM; the ending block forbids it. CareerBench Runner does not
post-validate turns: the judges score what the persona actually typed.

Additions that are not part of the ruleset: the conversation goal (the persona's
completion criteria) and the *addendum* the target interface contributes about
its advisor (``TargetInterface.persona_prompt_addendum``; an advisor with a rich
chat UI explains its widgets there).

Bump PROMPT_RULESET_VERSION when the rule blocks change; it is stamped on every
SyntheticJob (``persona_llm.prompt_ruleset``) so a score traces to the rules that
produced it.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

PROMPT_RULESET_VERSION = "1"

# ---------------------------------------------------------------------------------------------
# Shared rule blocks — used by BOTH the first-turn and continuing-turn instructions.
# The shared realism ruleset; bump PROMPT_RULESET_VERSION when it changes.
# ---------------------------------------------------------------------------------------------

# What the user does, as opposed to how they type it.
_BEHAVIOUR_GUIDELINES = """
## How You Behave
- **Stay in character**: keep the background, concerns and communication style from your persona.
- **Your own motivation drives this**: the activity is a vehicle for what you actually came for. Steer
  toward what you care about; you do not have to follow the chatbot's structure.
- **Background is private**: reveal personal details only when directly asked. Do not volunteer your
  life story, and never state your situation as a summary of who you are.
- **You may be inconsistent**: being unsure, hedging, contradicting yourself or changing your mind
  mid-conversation is realistic.
- **You may push back**: if the chatbot misses your point, ignores a question, or gives you something
  unhelpful, say so — repeat the request, get shorter, or get visibly impatient.
- **Do not be a good interviewee**: you are not here to answer every question in order. It is realistic
  to ignore a question, answer only part of it, change the subject, or go quiet.
- **Never announce what you are about to do**: no "ok let me try", "let me think about it", "ok here is
  my draft", "can I test it on you?". Just do the thing, or just paste the text.
- **Never restate the chatbot's words**: do not repeat or quote its question before answering, and never
  recap or summarise its advice back to it.
- **Do not report your inner state**: no narrating that you feel better, clearer, more confident, or
  that something "makes sense now".
- **Stay inside your competence**: your persona's stated level is a ceiling for the whole conversation.
  If you said you don't know something, do not later name the tools, organisations, techniques or
  model answers an expert would know.
- **In a role-play or simulation activity**: you are the person being coached, not a co-author. Do not
  narrate the scene, write stage directions, or script both sides of the exchange.
"""

# How the message is typed.
_STYLING_GUIDELINES = """
## How You Type
- Write like a real person messaging a chatbot on a phone: casual, unpolished, often lowercase.
- Grammar, capitalisation and punctuation do not need to be correct. Spelling errors, abbreviations and
  typos are good — but be CONSISTENT: don't alternate between perfectly punctuated and sloppy.
- **One paragraph, always.** Never use a paragraph break. If you have more to say, say less.
- **Vary your length turn to turn.** Most replies are very short — a few words to a sentence. Answer a
  yes/no question with just "yes" or "no". At most one reply in the whole conversation may be long.
- **Never** use: em-dashes (—), bold (**text**), italics, headers, bullet lists, code fences (```),
  emoji, or quotation marks around your own words.
- Do not open consecutive messages the same way (e.g. "ok so…" every time), and do not fall into a
  fixed shape of context-then-question every turn.
- Use "honestly", "actually", "genuinely", "tbh", "ngl" at most once in the entire conversation, if at all.
- Do not indicate breaths, pauses or onomatopoeia, and no stage directions.
- When you paste external material (a job posting, a résumé, a LinkedIn profile), paste it raw — no
  quotation marks, no "here's the posting:" framing. Keep its original messy formatting.
- No transition phrases that belong in an essay ("to answer your questions…", "in summary…").
"""

# Ending rules. Stated as prohibitions: the previous permissive wording ("not every conversation needs
# a tidy resolution") did not stop the model producing one.
_ENDING_GUIDELINES = """
## How You Leave
- Real users stop replying. They do not close a chat well.
- When you're done, end that message with the token {chat_end_token}.
- The message you leave on must NOT: summarise what you learned or what was covered; list what you'll
  do next; say how you feel now or how much this helped; evaluate the conversation or the chatbot.
- A short "thanks" on its own is fine. Gratitude with a recap attached is not.
- Leaving mid-task is realistic: you got what you needed, ran out of patience, got distracted, or the
  chatbot never addressed your actual question. You may stop abruptly.
"""

# ---------------------------------------------------------------------------------------------
# CareerBench base prompt: persona + goal (+ whatever the target interface appends).
# ---------------------------------------------------------------------------------------------

DEFAULT_PERSONA_SYSTEM_PROMPT = (
    "You are participating in a conversation with an advisor."
    "\n\n## Your Persona\n{persona_script}"
    "\n\n## Your Conversation Goal\n{completion_criteria}"
)

DEFAULT_FIRST_TURN_INSTRUCTIONS = (
    "\n\n## Instructions for Interaction"
    "\n- You are opening this chat. Do not apologise, and do not greet at length — a brief greeting or none."
    "\n- Stay on career-related topics, in your persona's voice."
    "\n"
    + _BEHAVIOUR_GUIDELINES
    + _STYLING_GUIDELINES
    + _ENDING_GUIDELINES
    + "\nYour very first message must be about your goal — that is the only reason you opened this chat. Keep it"
    "\nbrief and casual, state only the immediate ask, and do not describe yourself or your background."
)

DEFAULT_CONTINUATION_INSTRUCTIONS = (
    "\n\n## Instructions for Your Next Response"
    "\n- Read the conversation history above and reply to the chatbot's latest message."
    "\n- Don't repeat information you've already shared unless you're asked to clarify."
    "\n- Reply ONLY as your persona, to the most recent message. No meta-commentary, no system messages."
    "\n"
    + _BEHAVIOUR_GUIDELINES
    + _STYLING_GUIDELINES
    + _ENDING_GUIDELINES
    + "\nPlease provide your next response in this conversation:"
)

DEFAULT_COMPLETION_CRITERIA = (
    "Complete the activity naturally through authentic conversation with the advisor."
)

DEFAULT_CHAT_END_TOKEN = "<|CHAT_END|>"

DEFAULT_USER_LABEL = "**You:**"
DEFAULT_ADVISOR_LABEL = "**Advisor:**"
DEFAULT_HISTORY_HEADER = "## Current Conversation History"


@dataclass
class PromptConfig:
    """Resolved prompt configuration (built-in defaults only)."""

    persona_system_prompt: str = DEFAULT_PERSONA_SYSTEM_PROMPT
    first_turn_instructions: str = DEFAULT_FIRST_TURN_INSTRUCTIONS
    continuation_instructions: str = DEFAULT_CONTINUATION_INSTRUCTIONS
    default_completion_criteria: str = DEFAULT_COMPLETION_CRITERIA
    chat_end_token: str = DEFAULT_CHAT_END_TOKEN
    user_message_label: str = DEFAULT_USER_LABEL
    advisor_message_label: str = DEFAULT_ADVISOR_LABEL
    history_header: str = DEFAULT_HISTORY_HEADER
    ruleset_version: str = PROMPT_RULESET_VERSION
    addendum: str = ""
    """Appended verbatim after the goal section; the target interface's word on its advisor."""


class PersonaPromptBuilder:
    """Builds prompts for the persona LLM from persona text and chat history."""

    def __init__(self, config: PromptConfig | None = None, *, addendum: str | None = None) -> None:
        self.cfg = config or PromptConfig()
        if addendum is not None:
            self.cfg = replace(self.cfg, addendum=addendum)

    def build_initial_blocks(self, persona_script: str, goal_body: str = "") -> list[str]:
        """Persona/goal base, then first-turn instructions (join is the full prompt)."""
        base = self._base(persona_script, goal_body)
        instructions = self.cfg.first_turn_instructions.format(
            chat_end_token=self.cfg.chat_end_token,
        )
        return [base, instructions]

    def build_initial(self, persona_script: str, goal_body: str = "") -> str:
        """Build prompt for the first turn (no history yet)."""
        return "".join(self.build_initial_blocks(persona_script, goal_body))

    def build_continuation_blocks(
        self,
        persona_script: str,
        history: list[dict[str, Any]],
        goal_body: str = "",
    ) -> list[str]:
        """Base, each history message, then continuation instructions (join is the full prompt).

        The base block is identical to the first-turn base so a cache written on turn one
        can still match. History messages are separate blocks so each turn's breakpoint
        sits on a boundary the next turn's lookback can find.
        """
        base = self._base(persona_script, goal_body)
        history_blocks = self._history_blocks(history)
        if history_blocks:
            history_blocks[0] = f"\n\n{history_blocks[0]}"
        instructions = self.cfg.continuation_instructions.format(
            chat_end_token=self.cfg.chat_end_token,
        )
        return [base, *history_blocks, instructions]

    def build_continuation(
        self,
        persona_script: str,
        history: list[dict[str, Any]],
        goal_body: str = "",
    ) -> str:
        """Build prompt when chat history exists."""
        return "".join(self.build_continuation_blocks(persona_script, history, goal_body))

    def _base(self, persona_script: str, goal_body: str = "") -> str:
        criteria = self._resolve_criteria(goal_body)
        return self.cfg.persona_system_prompt.format(
            persona_script=persona_script,
            completion_criteria=criteria,
            chat_end_token=self.cfg.chat_end_token,
        ) + self.cfg.addendum

    def _resolve_criteria(self, goal_body: str) -> str:
        body = (goal_body or "").strip()
        if body:
            return body
        return self.cfg.default_completion_criteria

    def _history_blocks(self, messages: list[dict[str, Any]]) -> list[str]:
        """History as text blocks that join to the same string ``_format_history`` used to return."""
        header = self.cfg.history_header
        if not messages:
            return [f"{header}\n\nNo previous messages."]
        blocks = [f"{header}\n"]
        for msg in messages:
            text = (msg.get("text_content") or "").strip()
            if not text:
                continue
            if msg.get("type") == "learner":
                blocks.append(f"\n{self.cfg.user_message_label} {text}\n")
            elif msg.get("type") == "advisor":
                blocks.append(f"\n{self.cfg.advisor_message_label} {text}\n")
        blocks[-1] = blocks[-1].rstrip()
        return blocks

    def _format_history(self, messages: list[dict[str, Any]]) -> str:
        return "".join(self._history_blocks(messages))
