### Fixed

- A hosted call's time limit counts from when the request arrives, so a call that waited too long in the queue is
  told the server is busy while the client is still waiting.
