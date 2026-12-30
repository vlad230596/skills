# Where to put files you create

- Throwaway (downloads, intermediate output, debug logs): the session scratchpad, or the system temp directory if
  there is none. It gets wiped, so never leave anything there that the user may want later.
- Possibly useful later (one-off scripts, bug reproducers, research results): `.scratch/` in the project root.
  - Start each script or note with a comment: what it is for, and the date.
  - Keep `.scratch/` out of version control. Git: create `.scratch/.gitignore` containing `*`.
    SVN: append `.scratch` to `svn:ignore` of the root; read the current value first, `propset` replaces it.
- Reusable (you or the user will run it again): `tools/` in the project, under version control. If it is useful across
  projects, suggest making it a skill.
- Do not create files above the project root: not in its parent folder, a drive root, or the home directory.
  A location the user named is fine.
- Do not make backup copies (`*.bak`, `*_backup`). Version control is the backup. To save uncommitted changes, write a
  patch: `svn diff > .scratch/<date>-<what>.patch` (same with `git diff`). Diffs skip untracked files; copy those to
  `.scratch/`.
- When you finish, delete your throwaway files from the project and say in one line what you left in `.scratch/`.
  Do not delete files you did not create.
