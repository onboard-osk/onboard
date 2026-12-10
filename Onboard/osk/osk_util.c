/*
 * Copyright © 2011-2013 Gerd Kohlberger <lowfi@chello.at>
 * Copyright © 2011-2014, 2016 marmuta <marmvta@gmail.com>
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

#include <signal.h>
#include <limits.h>
#include <glib-unix.h>

#include <X11/Xatom.h>
#include <X11/XKBlib.h>
#include <X11/extensions/XTest.h>
#include <X11/extensions/shape.h>

#ifdef USE_LANGUAGE_CLASSIFIER
#include <textcat.h>
#endif


typedef struct {
    PyObject_HEAD

    Atom atom_net_active_window;
#ifdef __FreeBSD__
#ifndef _NSIG
#define _NSIG NSIG
#endif
#endif
    PyObject* signal_callbacks[_NSIG];
    PyObject* onboard_toplevels;

    Atom* watched_root_properties;
    int  num_watched_root_properties;
    PyObject* root_property_callback;
    gboolean keep_on_top_filter_installed;
    gboolean root_property_filter_installed;
} OskUtil;

static Display* get_x_display(OskUtil* util);
static gboolean event_filter_keep_windows_on_top (XEvent *event,
                                                  gpointer user_data);
static gboolean event_filter_root_property_notify (XEvent *event,
                                                   gpointer user_data);

OSK_REGISTER_TYPE(OskUtil, osk_util, "Util")

static int
osk_util_init (OskUtil *util, PyObject *args, PyObject *kwds)
{
    Display* xdisplay;
    xdisplay = get_x_display(util);
    if (xdisplay) // not on wayland?
    {
        util->atom_net_active_window = \
                            XInternAtom (xdisplay, "_NET_ACTIVE_WINDOW", True);
    }

    return 0;
}

static void
osk_util_dealloc (OskUtil *util)
{
    gsize i;

    if (util->keep_on_top_filter_installed)
        osk_x_remove_event_filter (event_filter_keep_windows_on_top, util);
    if (util->root_property_filter_installed)
        osk_x_remove_event_filter (event_filter_root_property_notify, util);

    for (i=0; i<G_N_ELEMENTS(util->signal_callbacks); i++)
    {
        Py_XDECREF(util->signal_callbacks[i]);
        util->signal_callbacks[i] = NULL;
    }

    Py_XDECREF(util->onboard_toplevels);
    util->onboard_toplevels = NULL;

    Py_XDECREF(util->root_property_callback);
    util->root_property_callback = NULL;

    PyMem_Free(util->watched_root_properties);

    OSK_FINISH_DEALLOC (util);
}

static Display*
get_x_display (OskUtil* util)
{
    (void) util;
    return osk_x_get_display ();
}

static PyObject *
osk_util_set_x_property (PyObject *self, PyObject *args)
{
    OskUtil *util = (OskUtil*) self;
    int wid;
    char* property_name;
    PyObject* property_value;
    Atom value_name;

    Display* xdisplay = get_x_display(util);
    if (xdisplay == NULL)
    {
        PyErr_SetString(PyExc_TypeError, "Not an X display");
        return NULL;
    }

    if (!PyArg_ParseTuple (args, "isO:set_x_property",
                           &wid, &property_name, &property_value))
        return NULL;

    value_name  = XInternAtom(xdisplay, property_name, False);

    if (PyInt_Check(property_value))
    {
        guint32 int_value = (guint32) PyInt_AsLong(property_value);
        XChangeProperty (xdisplay, wid,
                         value_name, XA_CARDINAL, 32, PropModeReplace,
                         (guchar*) &int_value, 1);
    }
    else if (PyUnicode_Check(property_value))
    {
        Atom atom_value;
        PyObject* string_value = PyUnicode_AsUTF8String(property_value);
        if (!string_value)
        {
            PyErr_SetString(PyExc_ValueError, "failed to encode value as utf-8");
            return NULL;
        }
        atom_value = XInternAtom(xdisplay,
                                 PyString_AsString(string_value), False);
        XChangeProperty (xdisplay, wid,
                         value_name, XA_ATOM, 32, PropModeReplace,
                         (guchar*) &atom_value, 1);

        Py_DECREF(string_value);
    }
    else
    {
        PyErr_SetString(PyExc_TypeError, "Unsupported value type");
        return NULL;
    }
    Py_RETURN_NONE;
}

static gboolean
signal_handler(gpointer user_data)
{
    PyGILState_STATE state = PyGILState_Ensure();
    PyObject* callback = (PyObject*) user_data;
    PyObject* arglist = NULL;

    PyObject* result  = PyObject_CallObject(callback, arglist);
    Py_XDECREF(arglist);
    Py_XDECREF(result);

    PyGILState_Release(state);
    return True;
}

static PyObject *
osk_util_set_unix_signal_handler (PyObject *self, PyObject *args)
{
    OskUtil *util = (OskUtil*) self;
    int signal = 0;
    PyObject*        callback = NULL;

    if (!PyArg_ParseTuple (args, "IO", &signal, &callback))
        return NULL;

    Py_XINCREF(callback);              /* Add a reference to new callback */
    Py_XDECREF(util->signal_callbacks[signal]); /* Dispose of previous callback */
    util->signal_callbacks[signal] = callback;  /* Remember new callback */

    g_unix_signal_add(signal, signal_handler, callback);

    Py_RETURN_NONE;
}


static PyObject *
get_gtk4_surface (PyObject *object)
{
    PyObject *surface = NULL;
    PyObject *native = NULL;

    if (!object || object == Py_None)
        Py_RETURN_NONE;

    /* A Gdk.Surface (or a compatible native-handle wrapper) is accepted
     * directly.  Otherwise unwrap Gtk.Widget.get_surface(), with get_native()
     * as a fallback for widgets whose own surface is NULL. */
    if (PyObject_HasAttrString (object, "get_xid"))
    {
        Py_INCREF (object);
        return object;
    }

    surface = PyObject_CallMethod (object, "get_surface", NULL);
    if (!surface)
    {
        if (!PyErr_ExceptionMatches (PyExc_AttributeError))
            return NULL;
        PyErr_Clear ();
    }

    if (!surface)
    {
        native = PyObject_CallMethod (object, "get_native", NULL);
        if (!native)
        {
            PyErr_Clear ();
            Py_RETURN_NONE;
        }
        surface = PyObject_CallMethod (native, "get_surface", NULL);
        Py_DECREF (native);
    }

    if (!surface)
        return NULL;
    return surface;
}

static Window
get_xid_of_gtkwidget (PyObject *widget)
{
    Window xid = None;
    PyObject *surface;
    PyObject *value;

    if (!widget || widget == Py_None)
        return None;
    if (PyLong_Check (widget))
        return (Window) PyLong_AsUnsignedLong (widget);

    surface = get_gtk4_surface (widget);
    if (!surface || surface == Py_None)
        goto done;
    if (!PyObject_HasAttrString (surface, "get_xid"))
        goto done;

    value = PyObject_CallMethod (surface, "get_xid", NULL);
    if (value)
    {
        xid = (Window) PyLong_AsUnsignedLong (value);
        Py_DECREF (value);
    }

done:
    Py_XDECREF (surface);
    if (PyErr_Occurred ())
        PyErr_Clear ();
    return xid;
}

/* Replacement for gdk_x11_screen_get_active_window().
 * The gdk original somehow failed repeatedly with X error BadWindow on
 * Francesco's system.
 */
static Window
osk_util_get_active_window (OskUtil* util)
{
    Display* xdisplay = get_x_display(util);
    Window result = None;
    Atom actual_type;
    gint actual_format;
    gulong nwindows;
    gulong nleft;
    guchar *data = NULL;

    Window root;
    OskXErrorTrap trap;

    if (!xdisplay)
        return None;
    root = DefaultRootWindow (xdisplay);

    osk_x_error_trap_push (&trap, xdisplay);
    if (XGetWindowProperty (xdisplay, root,
                util->atom_net_active_window,
                0, 1, False, XA_WINDOW,
                &actual_type, &actual_format,
                &nwindows, &nleft, &data)
            == Success)
    {
        if ((actual_type == XA_WINDOW) && (actual_format == 32) && (data))
        {
            Window window = *(Window *) data;
            if (window != None)
                result = window;
        }
    }

    if (osk_x_error_trap_pop (&trap))
        result = None;

    if (data)
        XFree (data);

    return result;
}


// Raise Onboard's windows on top of unity dash and full-screen windows.
static void
raise_windows_to_top (OskUtil *util)
{
    int i, n;
    Display* xdisplay = get_x_display(util);
    XTextProperty text_prop = {NULL};

    // find xid of the active window (_NET_ACTIVE_WINDOW)
    Window parent_xid = None;
    Window active_xid = osk_util_get_active_window(util);
    if (active_xid != None)
    {
        int ret;

        // Is the active window unity dash or unity-2d dash?
        OskXErrorTrap trap;
        osk_x_error_trap_push (&trap, xdisplay);
        ret = XGetWMName(xdisplay, active_xid, &text_prop);
        if (!osk_x_error_trap_pop (&trap) && ret)
        {
            if (// Precise
                strcmp((char*)text_prop.value, "launcher") == 0 ||
                strcmp((char*)text_prop.value, "Dash") == 0 ||
                strcmp((char*)text_prop.value, "unity-2d-shell") == 0 ||
                // Quantal
                strcmp((char*)text_prop.value, "unity-launcher") == 0 ||
                strcmp((char*)text_prop.value, "unity-dash") == 0
                )
            {
                //printf("%s, 0x%x\n", text_prop.value, active_xid);
                parent_xid = active_xid;
            }
        }
    }

    // Loop through onboard's toplevel windows.
    n = PySequence_Length(util->onboard_toplevels);
    for (i = 0; i < n; i++)
    {
        Window xid;
        PyObject* window = PySequence_GetItem(util->onboard_toplevels, i);
        if (window == NULL)
            break;

        xid = get_xid_of_gtkwidget(window);
        if (xid)
        {
            // Raise onboard.
            // TransientForHint=None seems to be enough to rise over
            // full-screen windows.
            //printf("raising on top of 0x%x\n", parent_xid);
            XSetTransientForHint (xdisplay, xid, parent_xid);
            XRaiseWindow(xdisplay, xid);
        }
        Py_DECREF(window);
    }
}

static gboolean
event_filter_keep_windows_on_top (XEvent *event, gpointer user_data)
{
    OskUtil *util = user_data;
    PyGILState_STATE state = PyGILState_Ensure();

    if (event->type == PropertyNotify)
    {
        XPropertyEvent *e = (XPropertyEvent *) event;
        if (e->atom == util->atom_net_active_window)
        {
            raise_windows_to_top(util);
        }
    }

    PyGILState_Release(state);

    return G_SOURCE_CONTINUE;
}

static PyObject *
osk_util_keep_windows_on_top (PyObject *self, PyObject *args)
{
    OskUtil *util = (OskUtil*) self;
    PyObject* windows = NULL;

    Display* xdisplay = get_x_display(util);
    if (xdisplay == NULL)
        Py_RETURN_NONE;

    if (!PyArg_ParseTuple (args, "O", &windows))
        return NULL;

    if (!PySequence_Check(windows))
    {
        PyErr_SetString(PyExc_ValueError, "expected sequence type");
        return NULL;
    }

    XSelectInput (xdisplay, DefaultRootWindow (xdisplay), PropertyChangeMask);

    Py_XINCREF(windows);
    Py_XDECREF(util->onboard_toplevels);
    util->onboard_toplevels = windows;

    // raise windows immediately on top of existing full-screen windows
    raise_windows_to_top(util);

    // install filter to raise them again when top-levels are activated
    if (!util->keep_on_top_filter_installed)
    {
        osk_x_add_event_filter (event_filter_keep_windows_on_top, util);
        util->keep_on_top_filter_installed = True;
    }
    Py_RETURN_NONE;
}

static gboolean
event_filter_root_property_notify (XEvent *event, gpointer user_data)
{
    OskUtil *util = user_data;
    PyGILState_STATE state = PyGILState_Ensure ();

    if (event->type == PropertyNotify)
    {
        XPropertyEvent *e = (XPropertyEvent *) event;
        int i;
        Atom* atoms = util->watched_root_properties;
        PyObject* callback = util->root_property_callback;
        for (i=0; i<util->num_watched_root_properties; i++)
        {
            if (e->atom == atoms[i])
            {
                char* name = XGetAtomName(e->display, e->atom);
                PyObject* arglist = Py_BuildValue("(s)", name);
                if (arglist)
                {
                    osk_util_idle_call(callback, arglist);
                    Py_DECREF(arglist);
                }
                XFree(name);
            }
        }

    }

    PyGILState_Release(state);

    return G_SOURCE_CONTINUE;
}

static PyObject *
osk_util_connect_root_property_notify (PyObject *self, PyObject *args)
{
    OskUtil *util = (OskUtil*) self;
    PyObject* properties = NULL;
    PyObject* callback = NULL;
    int i, n;

    Display* xdisplay = get_x_display(util);
    if (xdisplay == NULL)
        Py_RETURN_NONE;

    if (!PyArg_ParseTuple (args, "OO", &properties, &callback))
        return NULL;

    if (!PySequence_Check(properties))
    {
        PyErr_SetString(PyExc_ValueError, "expected sequence type");
        return NULL;
    }

    n = PySequence_Length(properties);
    util->watched_root_properties = (Atom*) PyMem_Realloc(
                          util->watched_root_properties, sizeof(Atom) * n);
    util->num_watched_root_properties = 0;

    for (i = 0; i < n; i++)
    {
        PyObject* str_prop;
        PyObject* property;
        char* str;
        Atom atom;

        property  = PySequence_GetItem(properties, i);
        if (property == NULL)
            break;
        if (!PyUnicode_Check(property))
        {
            Py_DECREF(property);
            PyErr_SetString(PyExc_ValueError, "elements must be unicode strings");
            return NULL;
        }
        str_prop = PyUnicode_AsUTF8String(property);
        if (!str_prop)
        {
            Py_DECREF(property);
            PyErr_SetString(PyExc_ValueError, "failed to encode value as utf-8");
            return NULL;
        }

        str = PyString_AsString(str_prop);
        atom = XInternAtom(xdisplay, str, True);
        util->watched_root_properties[i] = atom;   // may be None

        Py_DECREF(str_prop);
        Py_DECREF(property);
    }
    util->num_watched_root_properties = n;

    Py_XINCREF(callback);                 /* Add a reference to new callback */
    Py_XDECREF(util->root_property_callback); /* Dispose of previous callback */
    util->root_property_callback = callback;    /* Remember new callback */

    XSelectInput (xdisplay, DefaultRootWindow (xdisplay), PropertyChangeMask);

    if (!util->root_property_filter_installed)
    {
        osk_x_add_event_filter (event_filter_root_property_notify, util);
        util->root_property_filter_installed = True;
    }
    Py_RETURN_NONE;
}

static PyObject*
get_window_name(Display* display, Window window)
{
    XTextProperty prop;
    int len;
    char **list = NULL;
    PyObject* result = NULL;
    Status stat;
    Atom _NET_WM_NAME = XInternAtom(display, "_NET_WM_NAME", True);

//  Display *xdisplay = gdk_x11_display_get_xdisplay (display);
//  OskUtil *util = (OskUtil*) self;
//  Display* xdisplay = get_x_display(util);
    OskXErrorTrap trap;
    osk_x_error_trap_push (&trap, display);
    stat = XGetTextProperty(display, window, &prop, _NET_WM_NAME)
           ? Success : BadRequest;
    if (stat != Success || prop.nitems == 0)
        stat = XGetWMName(display, window, &prop);
    osk_x_error_trap_pop_ignored (&trap);
    if (stat != Success || prop.nitems == 0)
        Py_RETURN_NONE;

    if(prop.encoding == XA_STRING)
    {
        result = PyUnicode_FromString((char*)prop.value);
    }
    else if(!XmbTextPropertyToTextList(display, &prop, &list, &len) && len > 0)
    {
        result = PyUnicode_FromString(list[0]);
        XFreeStringList(list);
    }
    XFree(prop.value);

    if (result)
        return result;

    Py_RETURN_NONE;
}

/*
 * Return the name of the active window manager.
 */
static PyObject *
osk_util_get_current_wm_name (PyObject *self)
{
    OskUtil *util = (OskUtil*) self;
    PyObject* result = NULL;
    Display* xdisplay = get_x_display(util);
    Atom _NET_SUPPORTING_WM_CHECK;

    if (xdisplay == NULL)
        Py_RETURN_NONE;

    _NET_SUPPORTING_WM_CHECK =
                        XInternAtom(xdisplay, "_NET_SUPPORTING_WM_CHECK", True);
    if (_NET_SUPPORTING_WM_CHECK != None)
    {
        Window        root = DefaultRootWindow (xdisplay);
        Atom          actual_type = None;
        int           actual_format = 0;
        unsigned long nwindows = 0, nleft = 0;
        Window        *xwindows = NULL;
        OskXErrorTrap trap;

        osk_x_error_trap_push (&trap, xdisplay);
        XGetWindowProperty (xdisplay, root,
                            _NET_SUPPORTING_WM_CHECK, 0L, UINT_MAX, False,
                            XA_WINDOW, &actual_type, &actual_format,
                            &nwindows, &nleft, (unsigned char **) &xwindows);
        if (osk_x_error_trap_pop (&trap) == 0 &&
            actual_type == XA_WINDOW && nwindows > 0 && xwindows &&
            xwindows[0] != None)
            result = get_window_name(xdisplay, xwindows[0]);

        if (xwindows)
            XFree(xwindows);
    }

    if (result)
        return result;
    Py_RETURN_NONE;
}

static PyObject *
osk_util_remove_atom_from_property(PyObject *self, PyObject *args)
{
    OskUtil *util = (OskUtil*) self;
    PyObject* window = NULL;
    PyObject* result = NULL;
    char* property_name = NULL;
    char* value_name = NULL;

    Atom property_atom;
    Atom value_atom;
    Window xwindow;

    Display* xdisplay = get_x_display(util);
    if (xdisplay == NULL)
    {
        PyErr_SetString(PyExc_TypeError, "Not an X display");
        return NULL;
    }

    if (!PyArg_ParseTuple (args, "Oss", &window, &property_name, &value_name))
        return NULL;

    property_atom = XInternAtom(xdisplay, property_name, True);
    value_atom    = XInternAtom(xdisplay, value_name, True);
    xwindow = get_xid_of_gtkwidget(window);
    if (property_atom != None &&
        value_atom != None &&
        xwindow)
    {
        Atom          actual_type;
        int           actual_format;
        unsigned long nstates, nleft;
        Atom         *states;

        // Get all current states
        XGetWindowProperty (xdisplay, xwindow, property_atom,
                            0L, 12L, False,
                            XA_ATOM, &actual_type, &actual_format,
                            &nstates, &nleft, (unsigned char **) &states);
        if (actual_type == XA_ATOM)
        {
	    unsigned int i;
            int new_len;
            Atom new_states[12];
            Bool value_found = False;

            for (i=0, new_len=0; i<nstates; i++)
                if (states[i] == value_atom)
                    value_found = True;
                else
                    new_states[new_len++] = states[i];

            // Set the new states without value_atom
            if (value_found)
                XChangeProperty (xdisplay, xwindow, property_atom, XA_ATOM,
                               32, PropModeReplace, (guchar*) new_states, new_len);

            result = PyBool_FromLong(value_found);
        }
        XFree(states);
    }

    if (result)
        return result;
    Py_RETURN_NONE;
}


static PyObject *
osk_util_set_input_rect (PyObject *self, PyObject *args)
{
    OskUtil *util = (OskUtil*) self;
    PyObject *owin;
    Display *display = get_x_display (util);
    Window xid;
    int x, y, w, h;
    XRectangle rect;
    OskXErrorTrap trap;

    if (!PyArg_ParseTuple (args, "Oiiii:set_input_rect", &owin, &x, &y, &w, &h))
        return NULL;
    if (!display)
    {
        PyErr_SetString (PyExc_RuntimeError, "input shapes require X11");
        return NULL;
    }
    if (x < SHRT_MIN || x > SHRT_MAX || y < SHRT_MIN || y > SHRT_MAX ||
        w < 0 || w > USHRT_MAX || h < 0 || h > USHRT_MAX)
    {
        PyErr_SetString (PyExc_ValueError, "input rectangle is outside X11 limits");
        return NULL;
    }

    xid = get_xid_of_gtkwidget (owin);
    if (!xid)
    {
        PyErr_SetString (PyExc_ValueError,
                         "parameter 1 must expose a realized X11 surface");
        return NULL;
    }

    rect.x = (short) x;
    rect.y = (short) y;
    rect.width = (unsigned short) w;
    rect.height = (unsigned short) h;
    osk_x_error_trap_push (&trap, display);
    XShapeCombineRectangles (display, xid, ShapeInput, 0, 0, &rect, 1,
                             ShapeSet, Unsorted);
    if (osk_x_error_trap_pop (&trap))
    {
        PyErr_SetString (PyExc_RuntimeError,
                         "failed to set the X11 input shape");
        return NULL;
    }
    Py_RETURN_NONE;
}

typedef struct {
    PyObject *callback;
    PyObject *arglist;
} IdleData;

static gboolean
idle_call (IdleData *data)
{
    PyGILState_STATE state = PyGILState_Ensure ();
    PyObject *result;

    result = PyObject_CallObject(data->callback, data->arglist);
    if (result)
        Py_DECREF (result);
    else
        PyErr_Print ();

    Py_XDECREF (data->arglist);
    Py_DECREF (data->callback);

    PyGILState_Release (state);

    g_slice_free (IdleData, data);

    return FALSE;
}

void
osk_util_idle_call (PyObject* callback, PyObject* arglist)
{
    IdleData *data;

    data = g_slice_new (IdleData);
    data->callback = callback;
    data->arglist = arglist;

    Py_INCREF (data->callback);
    Py_XINCREF (data->arglist);

    g_idle_add ((GSourceFunc) idle_call, data);
}

static int
osk_x_error_ignore (Display *dpy, XErrorEvent *err)
{
    (void) dpy;
    (void) err;
    return 0;
}

static PyObject *
osk_util_set_x_error_ignore (PyObject *self, PyObject *args)
{
    (void) self;
    (void) args;
    XSetErrorHandler (osk_x_error_ignore);
    Py_RETURN_NONE;
}

static PyObject *
osk_util_get_window_geometry (PyObject *self, PyObject *args)
{
    OskUtil *util = (OskUtil*) self;
    Display *display = get_x_display (util);
    unsigned long xid;
    Window root, child;
    int x, y, root_x, root_y;
    unsigned int width, height, border, depth;
    OskXErrorTrap trap;
    Status ok;

    if (!PyArg_ParseTuple (args, "k:get_window_geometry", &xid))
        return NULL;
    if (!display)
    {
        PyErr_SetString (PyExc_RuntimeError, "window geometry requires X11");
        return NULL;
    }

    osk_x_error_trap_push (&trap, display);
    ok = XGetGeometry (display, (Window) xid, &root, &x, &y,
                       &width, &height, &border, &depth);
    if (ok)
        ok = XTranslateCoordinates (display, (Window) xid, root, 0, 0,
                                    &root_x, &root_y, &child);
    if (osk_x_error_trap_pop (&trap) || !ok)
    {
        PyErr_SetString (PyExc_RuntimeError, "failed to query X11 window geometry");
        return NULL;
    }
    return Py_BuildValue ("(iiii)", root_x, root_y, width, height);
}

static PyObject *
osk_util_move_resize (PyObject *self, PyObject *args)
{
    OskUtil *util = (OskUtil*) self;
    Display *display = get_x_display (util);
    unsigned long xid;
    int x, y;
    unsigned int width, height;
    XWindowAttributes attributes;
    XEvent event;
    Window root;
    OskXErrorTrap trap;

    if (!PyArg_ParseTuple (args, "kiiII:move_resize", &xid, &x, &y,
                           &width, &height))
        return NULL;
    if (!display)
    {
        PyErr_SetString (PyExc_RuntimeError, "window positioning requires X11");
        return NULL;
    }
    if (width == 0 || height == 0)
    {
        PyErr_SetString (PyExc_ValueError, "window dimensions must be positive");
        return NULL;
    }

    osk_x_error_trap_push (&trap, display);
    if (!XGetWindowAttributes (display, (Window) xid, &attributes))
    {
        osk_x_error_trap_pop_ignored (&trap);
        PyErr_SetString (PyExc_RuntimeError, "failed to query X11 window attributes");
        return NULL;
    }
    if (!attributes.override_redirect)
    {
        memset (&event, 0, sizeof (event));
        event.xclient.type = ClientMessage;
        event.xclient.window = (Window) xid;
        event.xclient.message_type = XInternAtom (display,
                                      "_NET_MOVERESIZE_WINDOW", False);
        event.xclient.format = 32;
        event.xclient.data.l[0] = NorthWestGravity | (1 << 8) | (1 << 9) |
                                  (1 << 10) | (1 << 11) | (1 << 12);
        event.xclient.data.l[1] = x;
        event.xclient.data.l[2] = y;
        event.xclient.data.l[3] = width;
        event.xclient.data.l[4] = height;
        root = DefaultRootWindow (display);
        XSendEvent (display, root, False,
                    SubstructureRedirectMask | SubstructureNotifyMask, &event);
    }
    XMoveResizeWindow (display, (Window) xid, x, y, width, height);
    XFlush (display);
    if (osk_x_error_trap_pop (&trap))
    {
        PyErr_SetString (PyExc_RuntimeError, "failed to move or resize X11 window");
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject *
osk_util_get_root_geometry (PyObject *self)
{
    OskUtil *util = (OskUtil*) self;
    Display *display = get_x_display (util);
    int screen;

    if (!display)
    {
        PyErr_SetString (PyExc_RuntimeError, "root geometry requires X11");
        return NULL;
    }
    screen = DefaultScreen (display);
    return Py_BuildValue ("(iiii)", 0, 0,
                          DisplayWidth (display, screen),
                          DisplayHeight (display, screen));
}

static PyObject *
osk_util_get_root_pointer (PyObject *self)
{
    OskUtil *util = (OskUtil*) self;
    Display *display = get_x_display (util);
    Window root, root_return, child_return;
    int root_x, root_y, win_x, win_y;
    unsigned int mask;
    OskXErrorTrap trap;
    Bool ok;

    if (!display)
    {
        PyErr_SetString (PyExc_RuntimeError, "root pointer requires X11");
        return NULL;
    }
    root = DefaultRootWindow (display);
    osk_x_error_trap_push (&trap, display);
    ok = XQueryPointer (display, root, &root_return, &child_return,
                        &root_x, &root_y, &win_x, &win_y, &mask);
    if (osk_x_error_trap_pop (&trap) || !ok)
    {
        PyErr_SetString (PyExc_RuntimeError, "failed to query X11 pointer");
        return NULL;
    }
    return Py_BuildValue ("(iiI)", root_x, root_y, mask);
}

static PyObject *
osk_util_set_override_redirect (PyObject *self, PyObject *args)
{
    OskUtil *util = (OskUtil*) self;
    Display *display = get_x_display (util);
    unsigned long xid;
    PyObject *value;
    XSetWindowAttributes attrs;
    OskXErrorTrap trap;
    int enabled;

    if (!PyArg_ParseTuple (args, "kO:set_override_redirect", &xid, &value))
        return NULL;
    if (!display)
    {
        PyErr_SetString (PyExc_RuntimeError, "override redirect requires X11");
        return NULL;
    }
    enabled = PyObject_IsTrue (value);
    if (enabled < 0)
        return NULL;
    attrs.override_redirect = enabled ? True : False;
    osk_x_error_trap_push (&trap, display);
    XChangeWindowAttributes (display, (Window) xid, CWOverrideRedirect, &attrs);
    XFlush (display);
    if (osk_x_error_trap_pop (&trap))
    {
        PyErr_SetString (PyExc_RuntimeError,
                         "failed to set X11 override-redirect hint");
        return NULL;
    }
    Py_RETURN_NONE;
}

struct OskMotifWmHints {
    unsigned long flags;
    unsigned long functions;
    unsigned long decorations;
    long input_mode;
    unsigned long status;
};

static PyObject *
osk_util_set_window_functions (PyObject *self, PyObject *args)
{
    OskUtil *util = (OskUtil*) self;
    Display *display = get_x_display (util);
    unsigned long xid, functions = 0;
    PyObject *options, *value;
    struct OskMotifWmHints hints = { 1, 0, 0, 0, 0 };
    Atom property;
    OskXErrorTrap trap;
    int enabled;

    if (!PyArg_ParseTuple (args, "kO:set_window_functions", &xid, &options))
        return NULL;
    if (!display)
    {
        PyErr_SetString (PyExc_RuntimeError, "window functions require X11");
        return NULL;
    }
    if (!PyDict_Check (options))
    {
        PyErr_SetString (PyExc_TypeError, "window functions must be a dictionary");
        return NULL;
    }
    value = PyDict_GetItemString (options, "resize");
    if (value)
    {
        enabled = PyObject_IsTrue (value);
        if (enabled < 0) return NULL;
        if (enabled) functions |= 2UL;
    }
    value = PyDict_GetItemString (options, "move");
    if (value)
    {
        enabled = PyObject_IsTrue (value);
        if (enabled < 0) return NULL;
        if (enabled) functions |= 4UL;
    }
    value = PyDict_GetItemString (options, "minimize");
    if (value)
    {
        enabled = PyObject_IsTrue (value);
        if (enabled < 0) return NULL;
        if (enabled) functions |= 8UL;
    }
    value = PyDict_GetItemString (options, "maximize");
    if (value)
    {
        enabled = PyObject_IsTrue (value);
        if (enabled < 0) return NULL;
        if (enabled) functions |= 16UL;
    }
    value = PyDict_GetItemString (options, "close");
    if (value)
    {
        enabled = PyObject_IsTrue (value);
        if (enabled < 0) return NULL;
        if (enabled) functions |= 32UL;
    }
    hints.functions = functions;
    property = XInternAtom (display, "_MOTIF_WM_HINTS", False);
    osk_x_error_trap_push (&trap, display);
    XChangeProperty (display, (Window) xid, property, property, 32,
                     PropModeReplace, (unsigned char*) &hints, 5);
    XFlush (display);
    if (osk_x_error_trap_pop (&trap))
    {
        PyErr_SetString (PyExc_RuntimeError,
                         "failed to set Motif window functions");
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject *
osk_util_set_window_type_hint (PyObject *self, PyObject *args)
{
    OskUtil *util = (OskUtil*) self;
    Display *display = get_x_display (util);
    unsigned long xid;
    const char *name;
    char atom_name[64];
    Atom property, value;
    OskXErrorTrap trap;

    if (!PyArg_ParseTuple (args, "ks:set_window_type_hint", &xid, &name))
        return NULL;
    if (!display)
    {
        PyErr_SetString (PyExc_RuntimeError, "window type hints require X11");
        return NULL;
    }
    if (strcmp (name, "dock") == 0)
        name = "_NET_WM_WINDOW_TYPE_DOCK";
    else if (strcmp (name, "normal") == 0)
        name = "_NET_WM_WINDOW_TYPE_NORMAL";
    else if (strcmp (name, "utility") == 0)
        name = "_NET_WM_WINDOW_TYPE_UTILITY";
    else if (strcmp (name, "dialog") == 0)
        name = "_NET_WM_WINDOW_TYPE_DIALOG";
    else if (strcmp (name, "desktop") == 0)
        name = "_NET_WM_WINDOW_TYPE_DESKTOP";
    else if (strcmp (name, "toolbar") == 0)
        name = "_NET_WM_WINDOW_TYPE_TOOLBAR";
    else if (strcmp (name, "menu") == 0)
        name = "_NET_WM_WINDOW_TYPE_MENU";
    else
    {
        PyErr_SetString (PyExc_ValueError, "unsupported X11 window type hint");
        return NULL;
    }
    g_strlcpy (atom_name, name, sizeof (atom_name));
    property = XInternAtom (display, "_NET_WM_WINDOW_TYPE", False);
    value = XInternAtom (display, atom_name, False);
    osk_x_error_trap_push (&trap, display);
    XChangeProperty (display, (Window) xid, property, XA_ATOM, 32,
                     PropModeReplace, (unsigned char*) &value, 1);
    XFlush (display);
    if (osk_x_error_trap_pop (&trap))
    {
        PyErr_SetString (PyExc_RuntimeError, "failed to set X11 window type");
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject *
osk_util_set_window_state (PyObject *self, PyObject *args,
                           const char *method, const char *state_name)
{
    OskUtil *util = (OskUtil*) self;
    Display *display = get_x_display (util);
    unsigned long xid;
    PyObject *value;
    int enabled;
    Window root;
    XEvent event;
    Atom state;
    OskXErrorTrap trap;

    if (!PyArg_ParseTuple (args, "kO", &xid, &value))
        return NULL;
    if (!display)
    {
        PyErr_Format (PyExc_RuntimeError, "%s requires X11", method);
        return NULL;
    }
    enabled = PyObject_IsTrue (value);
    if (enabled < 0)
        return NULL;
    root = DefaultRootWindow (display);
    state = XInternAtom (display, state_name, False);
    memset (&event, 0, sizeof (event));
    event.xclient.type = ClientMessage;
    event.xclient.window = (Window) xid;
    event.xclient.message_type = XInternAtom (display, "_NET_WM_STATE", False);
    event.xclient.format = 32;
    event.xclient.data.l[0] = enabled ? 1 : 0;
    event.xclient.data.l[1] = state;
    event.xclient.data.l[2] = None;
    event.xclient.data.l[3] = 1;
    osk_x_error_trap_push (&trap, display);
    XSendEvent (display, root, False,
                SubstructureRedirectMask | SubstructureNotifyMask, &event);
    XFlush (display);
    if (osk_x_error_trap_pop (&trap))
    {
        PyErr_Format (PyExc_RuntimeError, "failed to apply %s", method);
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject *
osk_util_set_input_focus (PyObject *self, PyObject *args)
{
    OskUtil *util = (OskUtil*) self;
    Display *display = get_x_display (util);
    unsigned long xid;
    OskXErrorTrap trap;

    if (!PyArg_ParseTuple (args, "k:set_input_focus", &xid))
        return NULL;
    if (!display)
    {
        PyErr_SetString (PyExc_RuntimeError, "setting input focus requires X11");
        return NULL;
    }
    osk_x_error_trap_push (&trap, display);
    XSetInputFocus (display, (Window) xid, RevertToPointerRoot, CurrentTime);
    XFlush (display);
    if (osk_x_error_trap_pop (&trap))
    {
        PyErr_SetString (PyExc_RuntimeError, "failed to set X11 input focus");
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject *
osk_util_set_above (PyObject *self, PyObject *args)
{
    return osk_util_set_window_state (self, args, "set_above",
                                      "_NET_WM_STATE_ABOVE");
}

static PyObject *
osk_util_set_sticky (PyObject *self, PyObject *args)
{
    return osk_util_set_window_state (self, args, "set_sticky",
                                      "_NET_WM_STATE_STICKY");
}

static PyObject *
osk_util_set_skip_taskbar (PyObject *self, PyObject *args)
{
    return osk_util_set_window_state (self, args, "set_skip_taskbar",
                                      "_NET_WM_STATE_SKIP_TASKBAR");
}

static PyObject *
osk_util_set_accept_focus (PyObject *self, PyObject *args)
{
    OskUtil *util = (OskUtil*) self;
    Display *display = get_x_display (util);
    unsigned long xid;
    PyObject *value;
    XWMHints *hints;
    int accept;
    OskXErrorTrap trap;

    if (!PyArg_ParseTuple (args, "kO:set_accept_focus", &xid, &value))
        return NULL;
    if (!display)
    {
        PyErr_SetString (PyExc_RuntimeError, "focus hints require X11");
        return NULL;
    }
    accept = PyObject_IsTrue (value);
    if (accept < 0)
        return NULL;
    hints = XGetWMHints (display, (Window) xid);
    if (!hints)
        hints = XAllocWMHints ();
    if (!hints)
        return PyErr_NoMemory ();
    hints->flags |= InputHint;
    hints->input = accept ? True : False;
    osk_x_error_trap_push (&trap, display);
    XSetWMHints (display, (Window) xid, hints);
    XFlush (display);
    XFree (hints);
    if (osk_x_error_trap_pop (&trap))
    {
        PyErr_SetString (PyExc_RuntimeError, "failed to set X11 input hint");
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject *
osk_util_raise_window (PyObject *self, PyObject *args)
{
    OskUtil *util = (OskUtil*) self;
    Display *display = get_x_display (util);
    unsigned long xid;
    OskXErrorTrap trap;

    if (!PyArg_ParseTuple (args, "k:raise_window", &xid))
        return NULL;
    if (!display)
    {
        PyErr_SetString (PyExc_RuntimeError, "raising windows requires X11");
        return NULL;
    }
    osk_x_error_trap_push (&trap, display);
    XRaiseWindow (display, (Window) xid);
    XFlush (display);
    if (osk_x_error_trap_pop (&trap))
    {
        PyErr_SetString (PyExc_RuntimeError, "failed to raise X11 window");
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyObject *
osk_util_get_active_window_py (PyObject *self)
{
    Window window = osk_util_get_active_window ((OskUtil*) self);
    if (window == None)
        Py_RETURN_NONE;
    return PyLong_FromUnsignedLong ((unsigned long) window);
}

static PyMethodDef osk_util_methods[] = {
    { "set_x_property",
        osk_util_set_x_property,
        METH_VARARGS, NULL },
    { "set_x_error_ignore",
        osk_util_set_x_error_ignore,
        METH_VARARGS, NULL },
    { "set_unix_signal_handler",
        osk_util_set_unix_signal_handler,
        METH_VARARGS, NULL },
    { "keep_windows_on_top",
        osk_util_keep_windows_on_top,
        METH_VARARGS, NULL },
    { "connect_root_property_notify",
        osk_util_connect_root_property_notify,
        METH_VARARGS, NULL },
    { "get_current_wm_name",
        (PyCFunction) osk_util_get_current_wm_name,
        METH_NOARGS, NULL },
    { "remove_atom_from_property",
       osk_util_remove_atom_from_property,
        METH_VARARGS, NULL },
    { "set_input_rect",
       osk_util_set_input_rect,
        METH_VARARGS, NULL },
    { "get_window_geometry",
       osk_util_get_window_geometry,
        METH_VARARGS, NULL },
    { "move_resize",
       osk_util_move_resize,
        METH_VARARGS, NULL },
    { "get_root_geometry",
       (PyCFunction) osk_util_get_root_geometry,
        METH_NOARGS, NULL },
    { "get_root_pointer",
       (PyCFunction) osk_util_get_root_pointer,
        METH_NOARGS, NULL },
    { "get_active_window",
       (PyCFunction) osk_util_get_active_window_py,
        METH_NOARGS, NULL },
    { "set_override_redirect",
       osk_util_set_override_redirect,
        METH_VARARGS, NULL },
    { "set_window_functions",
       osk_util_set_window_functions,
        METH_VARARGS, NULL },
    { "set_window_type_hint",
       osk_util_set_window_type_hint,
        METH_VARARGS, NULL },
    { "set_above",
       osk_util_set_above,
        METH_VARARGS, NULL },
    { "set_sticky",
       osk_util_set_sticky,
        METH_VARARGS, NULL },
    { "set_skip_taskbar",
       osk_util_set_skip_taskbar,
        METH_VARARGS, NULL },
    { "set_accept_focus",
       osk_util_set_accept_focus,
        METH_VARARGS, NULL },
    { "set_input_focus",
       osk_util_set_input_focus,
        METH_VARARGS, NULL },
    { "raise_window",
       osk_util_raise_window,
        METH_VARARGS, NULL },

    { NULL, NULL, 0, NULL }
};

