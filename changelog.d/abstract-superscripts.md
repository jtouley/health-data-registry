### Fixed

- Conference abstracts from IDWeek, SHEA, APIC, ICID and five other meetings keep superscripts: 10 to the 5th power
  reads 10^5, not "10 5", once the abstract's year is next read from the publisher's records. The text is now stored
  exactly as it was sent, and read as plain text afterwards.
- Leftover codes such as "&lt;" in abstract text now read as the character they stand for ("p <0.05").
- Where an abstract's text comes from a copy that loses raised and lowered characters, the answer now says so, and
  names the abstracts to check at their link.
