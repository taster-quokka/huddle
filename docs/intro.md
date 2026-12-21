# Introduction

Most ways of combining several AI services put them in a chat room.
That looks collaborative, but every bot re-reads the whole transcript,
they restate each other, and nobody enforces a budget. For a person
paying for subscriptions, the waste is the product.

huddle takes the opposite approach:

- A deterministic conductor (plain code) decides order, budget, and
  when to stop.
- Workers are the AI CLIs you already subscribe to, invoked headlessly
  under your own login and quota. No API keys, no extracted tokens.
- Each worker gets a role-scoped brief, never the full conversation.
  Research, implementation, and review stay separate.
- The reviewer may only agree in one line or list concrete
  objections. Identical objections twice stop the loop.
- Identical briefs are cached, so re-runs never spend quota twice.
- Every run leaves inspectable files and a one-screen summary of
  calls, time, rounds, and outcome.

Feedback wanted on: where the briefs lose information a worker
needed, which stop conditions misfire, and what a second pipeline
shape (beyond research → implement → review) should look like.
