Configuration file
==================

jaeger uses an internal YAML file to store configuration values. The default configuration as of
version |jaeger_version| is:

.. literalinclude:: ../../python/jaeger/etc/jaeger.yml
   :language: yaml

When jaeger is imported the default configuration is loaded. It then looks for user configuration files in ``$SDSSCORE_DIR/configuration/$OBSERVATORY/actors/jaeger.yaml`` and ``~/.config/sdss/jaeger.yaml`` (in that order). If found, the user file is used to update the default configuration. For example, a user file such as

.. code-block:: yaml

   # file: ~/.config/sdss/jaeger.yaml

   profiles:
     cannet:
       interface: cannet
       channels: [10.1.10.110]
       port: 19228
       buses: [1, 2, 3, 4]
       bitrate: 1000000


will update the ``cannet`` profile while modifying the remaining parameters.

When running jaeger from the :ref:`CLI <cli>`, it is possible to pass a user configuration file by calling ``jaeger --config <CONFIG-FILE> ...``. If not provided, the configuration file discovery default to the above logic.

The ``database`` section defines the connection to the SDSS database. The ``sdssdb`` models are selected from the name of the database: the ``sdss6db`` models are used if ``dbname`` contains ``sdss6db``, and the ``sdss5db`` models otherwise. For example, to use ``sdss6db``

.. code-block:: yaml

   database:
     dbname: sdss6db

jaeger always connects with the parameters in this section, and does not use the ``sdssdb`` profiles to connect automatically. If the ``sdssdb`` models have already been imported and connected before jaeger uses them, that connection is kept.

Positioners can be permanently disabled by adding them to ``fps.disabled_positioners``. Positioners disabled with the ``disable`` actor command are saved, with the date, commander, and optional ``--reason``, to the JSON file defined in ``fps.disabled_state_file``, and remain disabled after a restart until the ``enable`` command is used. To disable a positioner only until the next restart use ``disable --temporary``. If the file exists but cannot be read, jaeger will not start: fix the file, or remove it to start without manually disabled positioners. Set the option to ``null`` to not save the list.

.. code-block:: yaml

   fps:
     disabled_state_file: /data/logs/jaeger/disabled_positioners.json

To prevent the beta arms to take a value below 160 degrees (the point at which collisions are possible if the folded mode is :math:`\beta=180`) on can specify

.. code-block:: yaml

   safe_mode: true

And to define the minimum value of the beta arm

.. code-block:: yaml

   safe_mode:
      min_beta: 170
