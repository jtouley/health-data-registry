### Security

- The hosted server's query child now limits its data segment (`RLIMIT_DATA`) to the same bound as its address
  space, reports its own memory use back to the server, and the server warns, and its health page says so, when it
  runs as root, where read-only cache files don't protect the data.
