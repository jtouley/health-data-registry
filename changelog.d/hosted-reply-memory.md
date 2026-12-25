### Changed

- The hosted server no longer builds an answer whose rows are too large for it to hold (over 256 MiB before paging,
  `HDR_QUERY_REPLY_MB`): it says so and how to narrow the question. No answer is cut.
