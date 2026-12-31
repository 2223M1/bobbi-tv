"""Keep manual credentials in Kodi's masked dialog, never in a command or log."""


def prompt(dialog, title):
    import xbmcgui
    return dialog.input(title, option=xbmcgui.ALPHANUM_HIDE_INPUT)
