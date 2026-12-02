// SPDX-License-Identifier: GPL-2.0-only

#include <linux/backlight.h>
#include <linux/errno.h>
#include <linux/err.h>
#include <linux/module.h>

#define DEVICE_NAME "alienware13r3_oled_aux"
#define MAX_BRIGHTNESS 101
#define INITIAL_BRIGHTNESS 69

static struct backlight_device *panel_backlight;

static int panel_backlight_update_status(struct backlight_device *backlight)
{
	if (backlight->props.brightness < 0 ||
	    backlight->props.brightness > backlight->props.max_brightness)
		return -EINVAL;

	return 0;
}

static int panel_backlight_get_brightness(struct backlight_device *backlight)
{
	return backlight->props.brightness;
}

static const struct backlight_ops panel_backlight_ops = {
	.update_status = panel_backlight_update_status,
	.get_brightness = panel_backlight_get_brightness,
};

static int __init panel_backlight_init(void)
{
	struct backlight_properties properties = {
		.type = BACKLIGHT_PLATFORM,
		.max_brightness = MAX_BRIGHTNESS,
		.brightness = INITIAL_BRIGHTNESS,
	};

	panel_backlight = backlight_device_register(DEVICE_NAME, NULL, NULL,
						    &panel_backlight_ops,
						    &properties);
	if (IS_ERR(panel_backlight))
		return PTR_ERR(panel_backlight);

	pr_info("registered virtual backlight;\n");
	return 0;
}

static void __exit panel_backlight_exit(void)
{
	backlight_device_unregister(panel_backlight);
}

module_init(panel_backlight_init);
module_exit(panel_backlight_exit);

MODULE_DESCRIPTION("Virtual backlight sysfs bridge for Alienware 13 R3 OLED");
MODULE_AUTHOR("Psyrie");
MODULE_LICENSE("GPL");
