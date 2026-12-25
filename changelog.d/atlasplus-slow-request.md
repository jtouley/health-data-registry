### Changed

- A CDC AtlasPlus request that is too slow to answer is no longer sent again; the refresh stops with a plain
  message and the source keeps its last copy.
