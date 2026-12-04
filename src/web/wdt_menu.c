/* World Domination Tour in Yuri's Revenge's game-type menu.
 *
 * Red Alert 2's menu (dialog 0x10E) has a "World Domination Tour" button (control 0x6E3) and
 * Yuri's Revenge's does not, although gamemd's menu code still answers 0x6E3 (WOLWelcomeChoice 3)
 * and the whole WDT screen is in the binary. Nothing in the stock menu reaches it, so user32's
 * template swap hands the menu a template with the button added in the first free slot, under
 * Community. run_lift.py's `menu_button` patch makes the game's skin test accept the id, so the
 * game draws it like its neighbours. */
#include <stdint.h>

#include "map_dialog.h"

#define WDT_BUTTON_ID 0x6E3u
#define MENU_DIALOG 0x10Eu
#define TEMPLATE_BYTES 4096

#ifndef RA2_TARGET_GAME
static uint8_t g_menu[TEMPLATE_BYTES];
#endif

/* user32's swap hook, chained from map_search.c: the menu's template with the button. 0 leaves the
 * game's (Red Alert 2 already has the button). */
uint32_t web_wdt_menu_template(uint32_t id, uint32_t tmpl) {
#ifdef RA2_TARGET_GAME
    (void)id, (void)tmpl;
    return 0;
#else
    if (id != MENU_DIALOG) return 0;
    size_t n = ra2_dialog_add_button((const uint8_t *)(uintptr_t)tmpl, TEMPLATE_BYTES, g_menu, sizeof g_menu,
                                     WDT_BUTTON_ID, "GUI:PlayWDT", 425, 284, 108, 23);
    return n ? (uint32_t)(uintptr_t)g_menu : 0;
#endif
}
