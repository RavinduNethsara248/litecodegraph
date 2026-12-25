mod helper;

use helper::square;

fn main() {
    let v = square(5);
    print_value(v);
}

fn print_value(x: i32) {
    println!("{}", x);
}
