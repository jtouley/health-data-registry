### Fixed

- A private store whose hub read token is wrong or expired is now refused in plain words, naming the setting the
  maintainer needs to fix, instead of being treated as a store not reached. Before, a bad token quietly sent every
  MDHHS STI question to michigan.gov live and no one heard of it (#769). A dataset not created yet, or a hub that
  can't be reached, is still treated as not reached.
