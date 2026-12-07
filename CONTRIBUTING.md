# Contributing to Immurtable

This repository is the authoritative source for Immurtable. Contributions are
reviewed and merged directly through public pull requests.

1. Create a branch or fork from public `main`.
2. Make focused changes and update `flake.lock` when declared inputs change.
3. Run the complete check:

   ```sh
   nix flake check path:. --print-build-logs
   ```

4. Open a pull request to `main` and address review feedback. CI checks the
   public flake without deployment credentials.
5. After review and passing CI, a maintainer merges the pull request directly
   into `main`.
