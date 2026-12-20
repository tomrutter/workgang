`workgang run --fake` now uses the scripted fake runner. Before, the setting was lost when the project's config was reloaded, and tasks waited for an API key.
