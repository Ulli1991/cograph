#!/bin/sh
# Config.sh lines "NAME" or "NAME=VALUE" -> #define lines
sed -e 's/#.*//' -e '/^[[:space:]]*$/d' -e 's/=/ /' -e 's/^/#define /' "$1"
