"""One module for each source whose contract stores a query's answer (context.verifiedStatements), named by its id:
RECORDS, made-up rows as the publisher sends them, and EXPECTED, the rows each stored query gives for them, in the
contract's order. A module of its own, so two pull requests that add sources never edit the same lines."""
