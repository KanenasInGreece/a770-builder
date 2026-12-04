# config/

This folder holds the project's configuration: the registries that list every qualified model and its measured
numbers, one per card mode; `cards.json`, the shipped cards; the example environment file a new install copies and edits; and the template opencode
reads inside the sandbox. A card that is not shipped is added in `${XDG_CONFIG_HOME:-~/.config}/a770-builder/cards.local.json`, and a shipped id there is ignored. A relative `XDG_CONFIG_HOME` is ignored. The local card's `vk_device_select` is its PCI id followed by `!`. [running.md](../docs/src/running.md#configuration) explains how these layer together and which setting lives where.
