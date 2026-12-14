# Contributing

Thanks for taking a look. Issues, lab results and pull requests are all welcome.

## Before you open a pull request

1. Run the offline tests. They need no Infrahub and no switches; the commands are in the README.
2. Keep every design value in Infrahub. Templates, generators and checks read values from Infrahub and never
   hardcode them. A template has no default values: a missing value must stop the render.
3. Show a new check failing once. Add a test that makes the check fail on bad data before it passes on good data.
4. Change only what your change needs. A pull request renders a diff of every switch whose config changes; keep
   that diff limited to the switches you meant to touch.

## Reporting a problem

Open an issue with:

- what you ran, and on which version of EOS, cEOS, Infrahub and containerlab;
- what you expected and what happened;
- the command output or the lab result, with real numbers where you have them.

## Lab results

If you run the lab and get different results, especially for the two open cases, please open an issue with your
numbers and your setup. Results from real hardware are very welcome, because the lab runs cEOS.
