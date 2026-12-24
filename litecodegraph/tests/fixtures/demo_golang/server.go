package demo

import (
    "fmt"
    utils "demo/utils"
)

type Handler struct {
    Name string
}

func (h Handler) Serve() {
    result := utils.Compute(h.Name)
    fmt.Println(result)
}

func Start() {
    h := Handler{Name: "api"}
    h.Serve()
}
