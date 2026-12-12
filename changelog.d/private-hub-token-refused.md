### Fixed

- A private store whose hub read token is wrong, expired or not permitted is now refused in plain words, under its
  own refusal code (`private_store_token_refused`, so the hosted counters show it apart from other store problems),
  instead of being treated as a store not reached. Before, a bad token quietly sent every MDHHS STI question to
  michigan.gov live, and no one heard of it (#769). The refusal is kept for an hour, so each question doesn't send
  the same bad token again. A dataset not created yet or not visible to the token, which the hub can't tell apart,
  or a hub that can't be reached, is still treated as not reached, now with a warning in the server's log.
