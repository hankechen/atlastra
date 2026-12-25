from webapp import display_names as dn


def test_shown_name_goes_out_and_stored_name_comes_back():
    assert dn.to_display('{"name": "Kylian Mbappe-Lottin"}') == '{"name": "Kylian Mbappé"}'
    assert dn.to_stored("player:Kylian Mbappé") == "player:Kylian Mbappe-Lottin"


def test_other_names_and_params_are_left_alone():
    assert dn.to_display("Ethan Mbappé") == "Ethan Mbappé"
    assert dn.to_stored("Ethan Mbappé") == "Ethan Mbappé"
    assert dn.query({"name": ["Kylian Mbappé", "Pedri"], "q": ["Kylian Mbappé"]}) == {
        "name": ["Kylian Mbappe-Lottin", "Pedri"], "q": ["Kylian Mbappé"]}
