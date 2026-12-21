/*
 * Copyright © 2011, 2013 Gerd Kohlberger <lowfi@chello.at>
 * Copyright © 2011-2013, 2016-2017 marmuta <marmvta@gmail.com>
 *
 * This file is part of Onboard.
 *
 * Onboard is free software; you can redistribute it and/or modify
 * it under the terms of the GNU General Public License as published by
 * the Free Software Foundation; either version 3 of the License, or
 * (at your option) any later version.
 *
 * Onboard is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
 * GNU General Public License for more details.
 *
 * You should have received a copy of the GNU General Public License
 * along with this program. If not, see <http://www.gnu.org/licenses/>.
 */

#include "osk_module.h"

#include <glib-unix.h>

PyObject *__osk_error;

typedef struct {
    OskXEventFilterFunc func;
    gpointer            user_data;
} OskXEventFilter;

static Display *osk_xdisplay;
static GList *osk_x_event_filters;
static guint osk_x_event_source;
static OskXErrorTrap *osk_x_error_traps;

bool
osk_wayland_is_available (void)
{
    const char *backend = g_getenv ("GDK_BACKEND");
    const char *wayland = g_getenv ("WAYLAND_DISPLAY");
    const char *session = g_getenv ("XDG_SESSION_TYPE");

    if (backend && *backend)
    {
        const char *x11_entry = strstr (backend, "x11");
        const char *wayland_entry = strstr (backend, "wayland");

        if (x11_entry && wayland_entry)
            return wayland_entry < x11_entry;
        if (x11_entry)
            return false;
        if (wayland_entry)
            return true;
    }

    if (wayland && *wayland)
        return true;

    return session && strcmp (session, "wayland") == 0;
}

Display *
osk_x_get_display (void)
{
    if (osk_wayland_is_available ())
        return NULL;

    if (!osk_xdisplay)
        osk_xdisplay = XOpenDisplay (NULL);

    return osk_xdisplay;
}

static int
osk_x_trapped_error_handler (Display *display, XErrorEvent *error)
{
    OskXErrorTrap *trap;
    OskXErrorTrap *outermost;

    for (trap = osk_x_error_traps; trap; trap = trap->parent)
    {
        if (trap->display == display)
        {
            trap->error_code = error->error_code;
            return 0;
        }
    }

    /* Never swallow errors from GTK's or another library's Display. */
    outermost = osk_x_error_traps;
    while (outermost && outermost->parent)
        outermost = outermost->parent;
    if (outermost && outermost->previous_handler)
        return outermost->previous_handler (display, error);

    return 0;
}

void
osk_x_error_trap_push (OskXErrorTrap *trap, Display *display)
{
    memset (trap, 0, sizeof (*trap));
    trap->display = display;
    trap->parent = osk_x_error_traps;
    trap->previous_handler = XSetErrorHandler (osk_x_trapped_error_handler);
    osk_x_error_traps = trap;
}

int
osk_x_error_trap_pop (OskXErrorTrap *trap)
{
    int error;

    XSync (trap->display, False);
    error = trap->error_code;

    if (osk_x_error_traps == trap)
        osk_x_error_traps = trap->parent;
    XSetErrorHandler (trap->previous_handler);

    return error;
}

void
osk_x_error_trap_pop_ignored (OskXErrorTrap *trap)
{
    (void) osk_x_error_trap_pop (trap);
}

static gboolean
osk_x_dispatch_events (gint fd, GIOCondition condition, gpointer user_data)
{
    GList *snapshot;
    GList *node;
    Display *display = osk_xdisplay;

    (void) fd;
    (void) user_data;

    if (!display || (condition & (G_IO_ERR | G_IO_HUP | G_IO_NVAL)))
        return G_SOURCE_REMOVE;

    while (XPending (display))
    {
        XEvent event;
        Bool has_cookie = True;

        XNextEvent (display, &event);
        if (event.type == GenericEvent)
            has_cookie = XGetEventData (display, &event.xcookie);

        if (has_cookie)
        {
            snapshot = g_list_copy (osk_x_event_filters);
            for (node = snapshot; node; node = node->next)
            {
                OskXEventFilter *filter = node->data;

                /* A filter may unregister itself (and free its owner). */
                if (g_list_find (osk_x_event_filters, filter))
                    filter->func (&event, filter->user_data);
            }
            g_list_free (snapshot);
        }

        if (event.type == GenericEvent && has_cookie)
            XFreeEventData (display, &event.xcookie);
    }

    return G_SOURCE_CONTINUE;
}

void
osk_x_add_event_filter (OskXEventFilterFunc func, gpointer user_data)
{
    Display *display = osk_x_get_display ();
    OskXEventFilter *filter;

    if (!display)
        return;

    filter = g_new (OskXEventFilter, 1);
    filter->func = func;
    filter->user_data = user_data;
    osk_x_event_filters = g_list_prepend (osk_x_event_filters, filter);

    if (!osk_x_event_source)
        osk_x_event_source = g_unix_fd_add (ConnectionNumber (display),
                                           G_IO_IN | G_IO_ERR | G_IO_HUP,
                                           osk_x_dispatch_events, NULL);
}

void
osk_x_remove_event_filter (OskXEventFilterFunc func, gpointer user_data)
{
    GList *node;

    for (node = osk_x_event_filters; node; node = node->next)
    {
        OskXEventFilter *filter = node->data;
        if (filter->func == func && filter->user_data == user_data)
        {
            osk_x_event_filters = g_list_delete_link (osk_x_event_filters,
                                                      node);
            g_free (filter);
            break;
        }
    }
}

static PyMethodDef osk_methods[] = {
    { NULL, NULL, 0, NULL }
};

#if PY_MAJOR_VERSION >= 3
    static struct PyModuleDef moduledef = {
        PyModuleDef_HEAD_INIT,
        "osk",                /* m_name */
        "osk utility module", /* m_doc */
        -1,                   /* m_size */
        osk_methods,          /* m_methods */
        NULL,                 /* m_reload */
        NULL,                 /* m_traverse */
        NULL,                 /* m_clear */
        NULL,                 /* m_free */
    };
#endif

static PyObject *
moduleinit (void)
{
    PyObject *module;

    #if PY_MAJOR_VERSION >= 3
        module = PyModule_Create(&moduledef);
    #else
        module = Py_InitModule("osk", osk_methods);
    #endif
    if (module == NULL)
        Py_FatalError ("Failed to initialize the \"osk\" module.");

    __osk_error = PyErr_NewException ("osk.error", NULL, NULL);
    if (__osk_error == NULL)
        Py_FatalError ("Failed to create the \"osk.error\" exception.");

    Py_INCREF (__osk_error);
    PyModule_AddObject (module, "error", __osk_error);

    __osk_virtkey_register_type (module);
    __osk_devices_register_type (module);
    __osk_device_event_register_type (module);
    __osk_util_register_type (module);
    __osk_click_mapper_register_type (module);
    __osk_dconf_register_type (module);
    __osk_struts_register_type (module);
    __osk_audio_register_type (module);
    __osk_hunspell_register_type (module);
    __osk_uinput_register_type (module);
    __osk_udev_register_type (module);

    return module;
}

#if PY_MAJOR_VERSION < 3
    PyMODINIT_FUNC
    initosk(void)
    {
        moduleinit();
    }
#else
    PyMODINIT_FUNC
    PyInit_osk(void)
    {
        return moduleinit();
    }
#endif

