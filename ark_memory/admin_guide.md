# Heuristic Management Admin Guide

This guide explains how to manage the heuristics that govern memory retention and tiering in Arkivum.

## Overview
Heuristics determine which memories are automatically retained (via `remember`) and how they are categorized into tiers (`working`, `episodic`, `learned`, `core`, `procedural`).

## Configuration
The primary configuration file is `ark_memory/heuristics_config.json`.

### Key Parameters
- **Auto-Retention Rules**: Define patterns for content that should be automatically saved to specific namespaces and tiers.
- **Tiering Logic**: Weights and rules for promoting memories (e.g., moving from `working` to `learned`).
- **Namespace Mapping**: Defines the valid namespaces and their default behaviors.

## Managing Heuristics
To update heuristics:
1. Modify `ark_memory/heuristics_config.json`.
2. Validate the JSON structure.
3. Restart the `ark-memory` service to apply changes if necessary (though many are dynamic).

## Example Configuration
```json
{
  "auto_retain": {
    "coding": {
      "learned": ["fix", "decision", "architecture"]
    },
    "world": {
      "core": ["identity", "preference"]
    }
  }
}
```

## Troubleshooting
- **Memory not retained**: Check if the content matches any patterns in `heuristics_config.json`.
- **Incorrect tiering**: Verify the importance score and frequency of the memory.
