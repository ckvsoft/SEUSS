function showNotification(message, color) {
    const notification = document.createElement('div');
    notification.className = 'notification';
    notification.style.backgroundColor = color;
    notification.textContent = message;

    // Positioniere die Benachrichtigung
    notification.style.position = 'fixed';
    notification.style.top = document.body.children.length * 40 + 'px'; // 60px Abstand zwischen den Benachrichtigungen
    notification.style.right = '10px'; // Abstand vom rechten Rand
    notification.style.padding = '4px 12px';

    document.body.appendChild(notification);

    // Schließe die Benachrichtigung nach einigen Sekunden
    setTimeout(function () {
        document.body.removeChild(notification);
    }, 5000); // Schließe nach 5 Sekunden
}

function enableIpaddressInput(elem, id) {
    var input = document.getElementById(id);
    if (elem.checked) {
        // Input deaktivieren und Wert löschen
        input.disabled = true;
        input.value = '';
    } else {
        // Input aktivieren
        input.disabled = false;
    }
}

function clearGroup(elem) {
    var group = document.querySelectorAll("*[data_name]");
    var lastIndex = elem.name.lastIndexOf('_');
    var modifiedFieldName = elem.name.slice(0, lastIndex) + ':enabled';
    var element = document.querySelector('[name="' + modifiedFieldName + '"]');
    console.log('clearGroup modifiedFieldName: ' + modifiedFieldName)
    console.log('clearGroup group: ' + group)
    if (element && element.checked === false) {
        elem.checked = false;
        return;
    }
    for (var i = 0; i < group.length; i++) {
        if (group[i] != elem) {
            group[i].checked = false;
        } else {
            group[i].checked = true;
        }
    }
}

function addConfigEntry(paramName) {
    fetch('/add_config_entry', {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json',
        },
        body: JSON.stringify({
            param_name: paramName,
        }),
    })
        .then(response => response.json())
        .then(data => {
            if (data.status === 'success') {
                // Use the updated configuration here
                console.log('Updated Configuration:', data.config);
                config = data.config
                showNotification('Entry added successfully', 'green');
            } else {
                // Handle errors here
                console.error('Error adding the entry:', data.message);
                showNotification('Error adding the entry', 'red');
            }
        })
        .catch(error => {
            console.error('Error communicating with the server:', error);
            showNotification('Something went wrong. Please try again.', 'red');
        });
}

document.addEventListener('DOMContentLoaded', function () {
    // Remember the open/closed state of the left-column config
    // sections across page reloads (per section id, in this
    // browser only). Without a stored value the template default
    // (open/closed attribute) applies.
    document.querySelectorAll('.cfg-section').forEach(function (section) {
        if (!section.id) return;
        var storageKey = 'seuss-editor-section:' + section.id;
        try {
            var saved = localStorage.getItem(storageKey);
            if (saved === 'open' || saved === 'closed') {
                section.open = (saved === 'open');
            }
        } catch (e) { /* storage unavailable: template default */ }
        section.addEventListener('toggle', function () {
            try {
                localStorage.setItem(
                    storageKey, section.open ? 'open' : 'closed');
            } catch (e) { /* ignore: state just won't persist */ }
        });
    });

    // Left-column jump combobox: open exactly the chosen section
    // (closing the others -- the toggle handlers persist that) and
    // scroll it into view.
    var sectionJump = document.getElementById('cfgSectionJump');
    if (sectionJump) {
        sectionJump.addEventListener('change', function () {
            if (!sectionJump.value) return;
            document.querySelectorAll('.cfg-section').forEach(
                function (section) {
                    section.open = (section.id === sectionJump.value);
                });
            var target = document.getElementById(sectionJump.value);
            if (target) {
                target.scrollIntoView({behavior: 'smooth', block: 'start'});
            }
        });
    }

    var selectedSectionElement = document.getElementById('selectedSection');

    if (!selectedSectionElement) {
        console.error('Error: Element with ID "selectedSection" not found.');
        return;
    }

    // var allowedSections = ['pv_panels'];
    var allowedSections = [];

    // Fix: for not checked checkboxes
        var checkboxes = document.querySelectorAll('input[type="checkbox"]');
        checkboxes.forEach(function (checkbox) {
            console.log(checkbox.id);
            var hiddenInput = document.getElementById(checkbox.id + '_hidden');
            hiddenInput.disabled = checkbox.checked;

            checkbox.addEventListener('change', function () {
                console.log(this.name);
                hiddenInput.disabled = this.checked;
            });
        });

    function updateSectionFields() {
        var selectedSection = selectedSectionElement.value;
        console.log('Selected section:', selectedSection);

        // Hide all sections first
        var allSections = document.querySelectorAll('[id^="sectionFields_"]');
        allSections.forEach(function (section) {
            section.style.display = 'none';
        });

        var sendSectionButton = document.getElementById('sendSectionButton');
        sendSectionButton.style.display = allowedSections.includes(selectedSection) && selectedSection !== '' ? 'inline-block' : 'none';

        // Show only the selected section
        if (selectedSection !== '') {
            var selectedSectionData = config[selectedSection];
            var selectedSectionDiv = document.getElementById('sectionFields_' + selectedSection);

            if (!selectedSectionDiv) {
                console.error('Error: Element with ID "sectionFields_' + selectedSection + '" not found.');
                return;
            }

            selectedSectionDiv.innerHTML = '';

            for (var i = 0; selectedSectionData && i < selectedSectionData.length; i++) {
                var currentItem = selectedSectionData[i];

                var fieldset = document.createElement('fieldset');
                var legend = document.createElement('legend');
                var currentItemName = names[currentItem.name.toLowerCase()];
                var currentItemName = names[currentItem.name.toLowerCase()] ?? currentItem.name;

                legend.appendChild(document.createTextNode(currentItemName));
                fieldset.appendChild(legend);

                for (var fieldKey in currentItem) {
                    // Legacy SD-era knob, removed: the discharge limit
                    // is a GX ESS setting SEUSS only displays now.
                    if (fieldKey === 'max_discharge_power') continue;
                    if (fieldKey !== 'name') {
                        var label = document.createElement('label');
                        label.setAttribute('for', selectedSection + ':' + currentItem.name + ':' + fieldKey);
                        // fieldKey.capitalize()
                        const formattedText = fieldKey
                            .split("_")
                            .map(word => word.charAt(0).toUpperCase() + word.slice(1))
                            .join(" ");

                        if (tooltips && fieldKey in tooltips) {
                            label.appendChild(document.createTextNode(formattedText + " ℹ️"));
                            label.setAttribute('title', tooltips[fieldKey]);
                            label.setAttribute('class', "tooltip-icon");
                        } else {
                            label.appendChild(document.createTextNode(formattedText));
                        }

                        var input;
                        if (typeof currentItem[fieldKey] === 'boolean') {
                            label.style.display = 'inline-block';
                            label.style.marginRight = '8px';
                            input = document.createElement('input');
                            input.setAttribute('type', 'checkbox');
                            input.setAttribute('id', selectedSection + ':' + currentItem.name + ':' + fieldKey);
                            input.setAttribute('name', selectedSection + ':' + currentItem.name + ':' + fieldKey);
                            input.checked = currentItem[fieldKey]

                            if ('primary' === fieldKey) {
                                input.setAttribute('data_name', fieldKey);
                                input.addEventListener('input', function () {
                                    clearGroup(this);
                                });
                            }
                            if ('use_vrm' === fieldKey) {
                                input.setAttribute('data_name', fieldKey);
                                input.setAttribute('data_name_target', selectedSection + ':' + currentItem.name + ':ip_address');
                                input.addEventListener('input', function () {
                                    enableIpaddressInput(this, selectedSection + ':' + currentItem.name + ':ip_address');
                                });
                            }

                            var hiddenInput = document.createElement('input');
                            hiddenInput.setAttribute('type', 'hidden');
                            hiddenInput.setAttribute('name', selectedSection + ':' + currentItem.name + ':' + fieldKey);
                            hiddenInput.value = 'off';

                            input.addEventListener('input', function () {
                                hiddenInput.disabled = this.checked;
                            });

                            fieldset.appendChild(hiddenInput);

                        } else if (fieldKey === 'device_type') {
                            input = document.createElement('select');
                            input.setAttribute('id', selectedSection + ':' + currentItem.name + ':' + fieldKey);
                            input.setAttribute('name', selectedSection + ':' + currentItem.name + ':' + fieldKey);
                            [['vebus', 'VE.Bus (MultiPlus/Quattro)'],
                             ['multi_rs', 'Multi RS (experimental)']].forEach(
                                function (option) {
                                    var opt = document.createElement('option');
                                    opt.value = option[0];
                                    opt.textContent = option[1];
                                    if (String(currentItem[fieldKey]).toLowerCase() === option[0]) {
                                        opt.selected = true;
                                    }
                                    input.appendChild(opt);
                                });

                        } else {
                            input = document.createElement('input');
                            input.setAttribute('id', selectedSection + ':' + currentItem.name + ':' + fieldKey);
                            input.setAttribute('name', selectedSection + ':' + currentItem.name + ':' + fieldKey);
                            input.value = currentItem[fieldKey];
                            if (fieldKey.toLowerCase() === 'password' || fieldKey.toLowerCase() === 'api_key') {
                                input.setAttribute('type', 'password');
                                input.setAttribute('autocomplete', 'new-password');

                                var toggleButton = document.createElement('span');
                                toggleButton.textContent = '👁️';

                                (function (passwordInput, button) {
                                    button.addEventListener('click', function () {
                                        togglePasswordVisibility(passwordInput, button);
                                    });
                                })(input, toggleButton);

                                fieldset.appendChild(toggleButton);
                            } else {
                                input.setAttribute('type', 'text');
                            }
                        }

                        fieldset.appendChild(label);
                        fieldset.appendChild(input);
                        fieldset.appendChild(document.createElement('br'));
                    }
                }

                selectedSectionDiv.appendChild(fieldset);
            }

            // Show the selected section
            selectedSectionDiv.style.display = 'block';
        }
    }

    function togglePasswordVisibility(passwordInput, toggleButton) {
        console.log("togglePasswordVisibility");
        console.log(passwordInput.type);
        console.log(passwordInput.name);
        if (passwordInput.type === 'password') {
            passwordInput.type = 'text';
            toggleButton.textContent = '👁️';
        } else {
            passwordInput.type = 'password';
            toggleButton.textContent = '👁️';
        }
    }

    document.getElementById('sendSectionButton').addEventListener('click', function () {
        event.preventDefault();

        var selectedSection = selectedSectionElement.value;

        if (allowedSections.includes(selectedSection)) {
            // Use the selected section name here
            console.log('Selected section:', selectedSection);

            // Call the addConfigEntry function
            var paramName = selectedSection;  // use the selected section as paramName
            addConfigEntry(paramName);
        } else {
            console.error('Invalid section:', selectedSection);
        }
    });

    document.getElementById('meinFormular').addEventListener('submit', function (event) {
        event.preventDefault();

        var formData = new FormData(event.target);

        sendForm(formData).then(function () {
            console.log('Configuration saved and server is back online.');
            showNotification('Configuration saved and server is back online.', 'green');
            // Reload so the page shows the SAVED state: the strategy
            // toggle (cap <-> economic) only reliably hides/shows the
            // cap-only rules after a reload. The live toggle below
            // covers switching the dropdown, but saving never reloaded.
            setTimeout(function () { location.reload(); }, 1500);
        }).catch(function (error) {
            console.error('Error during the server operation:', error);
            showNotification('Something went wrong. Please try again.', 'red');
        });
    });

    function sendForm(formData) {
        return new Promise(function (resolve, reject) {
            fetch('/save_config', {
                method: 'POST',
                body: formData
            })
                .then(function (response) {
                    if (!response.ok) {
                        reject('Bad server response');
                    }
                    return response.json();
                })
                .then(function (responseData) {
                    resolve(responseData);
                })
                .catch(function (error) {
                    reject(error);
                });
        });
    }

    function waitUntilServerOnline(responseData) {
        // Führe eine GET-Anfrage an die "/check_is_online"-Route durch
        fetch('/check_is_online')
            .then(function (response) {
                if (!response.ok) {
                    throw new Error('Bad server response');
                }
                return response.text();
            })
            .then(function (status) {
                // Überprüfe den Status, ob der Server "OK" ist
                if (status === 'OK') {
                    // Wenn der Status "OK" ist, zeige die grüne Benachrichtigung an
                    showNotification('Configuration saved and server is back online.', 'green');
                    // Use responseData here
                    console.log('Serverantwort:', responseData);
                } else {
                    // Wenn der Status nicht "OK" ist, warte erneut und überprüfe erneut
                    setTimeout(function () {
                        waitUntilServerOnline(responseData);
                    }, 1000); // Warte 1 Sekunde und überprüfe erneut
                }
            })
            .catch(function (error) {
                console.error('Error checking the server status:', error);
            });
    }

    selectedSectionElement.addEventListener('change', updateSectionFields);

    updateSectionFields();
    var elementWithUseVRM = document.querySelector('[data_name="use_vrm"]');
    if (elementWithUseVRM) {
        var dataNameTarget = elementWithUseVRM.getAttribute('data_name_target');
        enableIpaddressInput(elementWithUseVRM, dataNameTarget);
    }
});
