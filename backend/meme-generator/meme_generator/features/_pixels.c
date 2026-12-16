/* Optional CPython helpers. All scratch space is local to one call. */
#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <stdint.h>
#include <string.h>

enum { MAX_PIXELS = 1 << 24, MAX_SIDE = 1024 };

typedef struct {
    uint32_t count;
    uint32_t sum[3];  /* At most 255 * 2^24, below UINT32_MAX. */
    uint8_t low[3];
    uint8_t high[3];
} Bin;

static void collect(Bin bins[256], const uint8_t *indices, const uint8_t *rgb, Py_ssize_t n)
{
    for (Py_ssize_t i = 0; i < n; ++i) {
        Bin *bin = &bins[indices[i]];
        ++bin->count;
        for (int c = 0; c < 3; ++c) {
            uint8_t v = rgb[3*i+c];
            bin->sum[c] += v;
            if (v < bin->low[c]) bin->low[c] = v;
            if (v > bin->high[c]) bin->high[c] = v;
        }
    }
}

/* Match numpy.rint's nearest-even rounding without a floating-point division. */
static int mean_channel(uint32_t sum, uint32_t count)
{
    uint32_t q = sum / count;
    uint32_t remainder = 2 * (sum % count);
    return (int)(q + (remainder > count || (remainder == count && (q & 1))));
}

static PyObject *refine(PyObject *self, PyObject *frames)
{
    PyObject *it = PyObject_GetIter(frames);
    if (!it) return NULL;
    Bin bins[256] = {0};
    for (int i = 0; i < 256; ++i) memset(bins[i].low, 255, 3);
    Py_ssize_t total = 0;
    PyObject *pair;
    while ((pair = PyIter_Next(it))) {
        PyObject *indices, *image;
        if (!PyTuple_Check(pair)) {
            PyErr_SetString(PyExc_TypeError, "expected a pair of byte strings");
            Py_DECREF(pair);
            Py_DECREF(it);
            return NULL;
        }
        if (!PyArg_ParseTuple(pair, "SS:refine", &indices, &image)) {
            Py_DECREF(pair);
            Py_DECREF(it);
            return NULL;
        }
        Py_ssize_t n = PyBytes_GET_SIZE(indices);
        if (n < 1 || n > MAX_PIXELS - total || PyBytes_GET_SIZE(image) != n * 3) {
            PyErr_SetString(PyExc_ValueError, "invalid palette input length");
            Py_DECREF(pair);
            Py_DECREF(it);
            return NULL;
        }
        total += n;
        const uint8_t *labels = (const uint8_t *)PyBytes_AS_STRING(indices);
        const uint8_t *rgb = (const uint8_t *)PyBytes_AS_STRING(image);
        Py_BEGIN_ALLOW_THREADS
        collect(bins, labels, rgb, n);
        Py_END_ALLOW_THREADS
        Py_DECREF(pair);
    }
    Py_DECREF(it);
    if (PyErr_Occurred()) return NULL;
    if (!total) return PyErr_Format(PyExc_ValueError, "no palette samples");

    char table[768] = {0};
    int length = 2;
    for (int i = 0; i < 256; ++i) {
        const Bin *bin = &bins[i];
        if (!bin->count) continue;
        if (i >= length) length = i + 1;
        for (int c = 0; c < 3; ++c) {
            int value = mean_channel(bin->sum[c], bin->count);
            if (value - bin->low[c] > 96 || bin->high[c] - value > 96) Py_RETURN_NONE;
            table[3*i+c] = (char)(uint8_t)value;
        }
    }
    return PyBytes_FromStringAndSize(table, 3 * length);
}

/* Input is packed RGB8, RGB8, native float32 RGB, native float64 alpha.
 * Use memcpy for potentially unaligned buffer reads. Never retain a buffer.
 * Preserve the two float32 operations before the float64 blend and truncate
 * like NumPy. Compile without fast math or floating-point contraction. */
static void composite(uint8_t *out, const uint8_t *front, const uint8_t *back,
                      const uint8_t *shift, const uint8_t *alpha, Py_ssize_t n)
{
    for (Py_ssize_t i = 0; i < n; ++i) {
        double weight;
        memcpy(&weight, alpha + i * sizeof(double), sizeof(double));
        for (int c = 0; c < 3; ++c) {
            Py_ssize_t j = 3*i+c;
            float delta;
            memcpy(&delta, shift + j * sizeof(float), sizeof(float));
            float lit = front[j] + delta;
            lit = lit < 0 ? 0 : (lit > 255 ? 255 : lit);
            float difference = lit - back[j];
            double result = back[j] + difference * weight;
            out[j] = !(result > 0) ? 0 : (result >= 255 ? 255 : (uint8_t)result);
        }
    }
}

static PyObject *blend(PyObject *self, PyObject *args)
{
    Py_buffer front, back, shift, alpha;
    if (!PyArg_ParseTuple(args, "y*y*y*y*:blend", &front, &back, &shift, &alpha)) return NULL;
    Py_ssize_t n = front.len / 3;
    PyObject *result = NULL;
    if (!n || n > MAX_SIDE * MAX_SIDE || front.len != 3*n || back.len != front.len ||
        shift.len != 3*n*(Py_ssize_t)sizeof(float) || alpha.len != n*(Py_ssize_t)sizeof(double)) {
        PyErr_SetString(PyExc_ValueError, "inconsistent RGB, light or alpha lengths");
    } else {
        result = PyBytes_FromStringAndSize(NULL, front.len);
        if (result) {
            uint8_t *dst = (uint8_t *)PyBytes_AS_STRING(result);
            Py_BEGIN_ALLOW_THREADS
            composite(dst, front.buf, back.buf, shift.buf, alpha.buf, n);
            Py_END_ALLOW_THREADS
        }
    }
    PyBuffer_Release(&alpha);
    PyBuffer_Release(&shift);
    PyBuffer_Release(&back);
    PyBuffer_Release(&front);
    return result;
}

static PyMethodDef methods[] = {
    {"refine", refine, METH_O, "Return a refined RGB palette, or None on excessive error."},
    {"blend", blend, METH_VARARGS, "Apply per-pixel lighting and blend to packed RGB bytes."},
    {NULL, NULL, 0, NULL}
};

static struct PyModuleDef module = {
    PyModuleDef_HEAD_INIT,
    .m_name = "_pixels",
    .m_size = -1,
    .m_methods = methods,
};

PyMODINIT_FUNC PyInit__pixels(void)
{
    return PyModule_Create(&module);
}
